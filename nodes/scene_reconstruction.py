"""Fixed-camera MoGe depth fusion and SAM3D joint rendering (ComfyUI 0.45.0).
Scene is a camera-space 2.5D mesh, not a complete room reconstruction.
"""
import json
import logging
import math
import numpy as np
import torch
import torch.nn.functional as F
from . import sam3d_render as R
from . import overlap

log = logging.getLogger('SAM31PGS')
SCENE = 'SAM31_PGS_SCENE'


def sample_indices(n, interval, limit):
    if n < 1 or interval < 1 or limit < 2:
        raise ValueError('Need a nonempty clip, interval >= 1 and max_keyframes >= 2')
    ix = sorted(set(range(0, n, interval)) | {n-1})
    if len(ix) > limit:
        ix = [ix[i] for i in np.linspace(0, len(ix)-1, limit).round().astype(int)]
    return ix


def dimensions(h, w, long_side):
    scale = min(1.0, float(long_side)/max(h,w)) if long_side else 1.0
    return max(1, round(h*scale)), max(1, round(w*scale))


def resize_image(image, h, w):
    x = image[..., :3].detach().to('cpu', torch.float32)
    return F.interpolate(x.movedim(-1,1), (h,w), mode='bilinear', align_corners=False).movedim(1,-1)


def person_union(track, frame, h, w, unpack=None):
    packed = track.get('packed_masks')
    if packed is None or packed.shape[1] == 0:
        return torch.zeros(h,w,dtype=torch.bool)
    if unpack is None:
        from comfy.ldm.sam3.tracker import unpack_masks
        unpack = unpack_masks
    # OR before unpacking; memory does not grow with the number of tracked people.
    one = packed[frame:frame+1,0].detach().cpu().clone()
    for k in range(1, packed.shape[1]):
        one |= packed[frame:frame+1,k].detach().cpu()
    mask = unpack(one).float()
    if mask.ndim != 3:
        raise ValueError('Unexpected SAM3 packed-mask layout')
    return F.interpolate(mask[:,None], (h,w), mode='nearest')[0,0] > .5


def dilate(mask, radius):
    return F.max_pool2d(mask[None,None].float(),2*radius+1,1,radius)[0,0] > .5 if radius else mask


def validate_track(track, n, size):
    if not isinstance(track,dict) or tuple(track.get('orig_size',size)) != tuple(size):
        raise ValueError('Use tracking data from the same source clip and resolution')
    p=track.get('packed_masks')
    if p is not None and (p.ndim < 3 or p.shape[0]!=n):
        raise ValueError('SAM3 tracking frame count differs from source clip')
    if int(track.get('n_frames',n))!=n:
        raise ValueError('SAM3 tracking frame count differs from source clip')


def camera_motion(reference, image, ref_exclude, exclude):
    """Feature-based motion guard. None means insufficient evidence, not a static camera."""
    import cv2
    def features(x,m,orb):
        rgb=(x.clamp(0,1).numpy()*255).astype(np.uint8)
        gray=cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        return orb.detectAndCompute(gray, (~m).numpy().astype(np.uint8)*255)
    orb=cv2.ORB_create(nfeatures=1600)
    ka,da=features(reference,ref_exclude,orb); kb,db=features(image,exclude,orb)
    if da is None or db is None or len(da)<12 or len(db)<12:
        return None
    matches=cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da,db,k=2)
    good=[p[0] for p in matches if len(p)==2 and p[0].distance < .75*p[1].distance]
    if len(good)<12: return None
    a=np.float32([ka[m.queryIdx].pt for m in good]); b=np.float32([kb[m.trainIdx].pt for m in good])
    mat,inliers=cv2.estimateAffinePartial2D(a,b,method=cv2.RANSAC,ransacReprojThreshold=2.0)
    if mat is None or inliers is None or inliers.sum()<10 or inliers.mean()<.5: return None
    h,w=reference.shape[:2]
    corners=np.float32([[0,0],[w-1,0],[0,h-1],[w-1,h-1],[w/2,h/2]])
    moved=corners@mat[:,:2].T+mat[:,2]
    return float(np.linalg.norm(moved-corners,axis=1).max()/max(h,w))


def fuse_depth(depths, valid, max_residual=.18, min_observations=1):
    """Align scale to best-coverage reference; never fuse masked people or inconsistent views."""
    d=torch.stack(depths).float().cpu(); m=torch.stack(valid).bool().cpu() & torch.isfinite(d) & (d>0)
    anchor=int(m.flatten(1).sum(1).argmax()); ref=d[anchor]; rm=m[anchor]
    if not rm.any(): raise ValueError('No visible background. Supply a clean background or use another clip.')
    scales=[]; accepted=[]; stack=[]; minimum=max(16, int(ref.numel()*.01))
    for i in range(len(d)):
        if i==anchor: scale=1.; residual=0.
        else:
            common=rm&m[i]
            if int(common.sum()) < minimum:
                scales.append(None); continue
            ratio=(ref[common]/d[i][common]).log(); center=torch.quantile(ratio,.5); scale=float(center.exp())
            residual=float(torch.quantile((ratio-center).abs(),.75))
            if not math.isfinite(scale) or not .1<=scale<=10 or residual>max_residual:
                scales.append(None); continue
        scales.append(scale);accepted.append(i)
        stack.append(torch.where(m[i],d[i]*scale,torch.nan))
    values=torch.stack(stack); support=torch.isfinite(values).sum(0)
    fused=values.nanmedian(0).values
    mask=(support>=min_observations)&torch.isfinite(fused)&(fused>0)
    if not mask.any(): raise ValueError('No scene depth meets min_observations; reduce it or add keyframes')
    return torch.where(mask,fused,torch.inf),mask,scales,accepted,anchor,support


def points_from_depth(depth, valid, focal_norm_y):
    h,w=depth.shape; f=float(focal_norm_y)*h
    y,x=torch.meshgrid(torch.arange(h,dtype=torch.float32)+.5,torch.arange(w,dtype=torch.float32)+.5,indexing='ij')
    z=torch.where(valid,depth,0.)
    points=torch.stack(((x-w/2)*z/f,(y-h/2)*z/f,z),-1)
    return torch.where(valid[...,None],points,torch.inf)


def scene_normals(points, valid, edge_threshold=.08):
    p=torch.where(valid[...,None],points,0.)
    # Central differences only across same-depth surfaces. One-sided at discontinuities.
    left=torch.roll(p,1,1); right=torch.roll(p,-1,1); up=torch.roll(p,1,0); down=torch.roll(p,-1,0)
    def neighbor(q, axis, shift):
        good=torch.roll(valid,shift,axis)&valid&((q[...,2]-p[...,2]).abs()<=edge_threshold*p[...,2].clamp_min(.01))
        if axis==0: good[0 if shift==1 else -1,:]=False
        else: good[:,0 if shift==1 else -1]=False
        return good
    l,r,u,d=neighbor(left,1,1),neighbor(right,1,-1),neighbor(up,0,1),neighbor(down,0,-1)
    dx=torch.where(r[...,None],right-p,0.)+torch.where(l[...,None],p-left,0.)
    dy=torch.where(d[...,None],down-p,0.)+torch.where(u[...,None],p-up,0.)
    n=torch.cross(dy,dx,dim=-1); norm=n.norm(dim=-1,keepdim=True)
    fallback=torch.tensor([0.,0.,-1.])
    n=torch.where(norm>1e-8,n/norm.clamp_min(1e-8),fallback)
    return torch.where(valid[...,None],n,0.)


def mesh_arrays(points, valid, stride=2, threshold=.06):
    p=points[::stride,::stride]; m=valid[::stride,::stride]; h,w=m.shape
    ids=torch.full((h,w),-1,dtype=torch.long);ids[m]=torch.arange(int(m.sum()))
    a,b,c,d=ids[:-1,:-1],ids[:-1,1:],ids[1:,1:],ids[1:,:-1]
    zs=torch.stack([p[:-1,:-1,2],p[:-1,1:,2],p[1:,1:,2],p[1:,:-1,2]])
    q=(a>=0)&(b>=0)&(c>=0)&(d>=0)
    q &= (zs.amax(0)-zs.amin(0)) <= threshold*zs.amin(0).clamp_min(.01)
    a,b,c,d=(x[q] for x in (a,b,c,d))
    faces=torch.cat([torch.stack([a,c,b],-1),torch.stack([a,d,c],-1)],0)
    if not len(faces): raise ValueError('Scene mesh has no valid triangles; reduce mesh_stride or increase mesh_edge_threshold')
    y,x=torch.meshgrid(torch.arange(h),torch.arange(w),indexing='ij')
    uv=torch.stack([x*stride/max(points.shape[1]-1,1),y*stride/max(points.shape[0]-1,1)],-1).float()[m]
    # Camera OpenCV -> glTF right-handed Y-up, Z-back (two sign flips preserve winding).
    return p[m]*torch.tensor([1.,-1.,-1.]),faces,uv


def shade_scene(normals,valid,scene_gray):
    n=normals*torch.tensor([1.,-1.,-1.]); light=F.normalize(torch.tensor([-.4,.7,.6]),dim=0)
    shade=(.30+.70*(n*light).sum(-1).clamp(0,1))*float(scene_gray)
    return torch.where(valid,shade,0.)[...,None].expand(-1,-1,3).contiguous()


def native_moge(model,image,resolution_level,fov_x,refine_steps):
    from comfy_extras.nodes_moge import MoGeInference
    return MoGeInference.execute(moge_model=model,image=image,resolution_level=resolution_level,
        fov_x_degrees=fov_x,batch_size=1,force_projection=True,apply_mask=True,refine_steps=refine_steps)[0]


def _uploaded_image(image, h, w):
    if image is None or image.ndim != 4 or len(image) != 1 or image.shape[-1] < 3:
        raise ValueError('uploaded_scene requires exactly one IMAGE at clean_background')
    # Center crop to the source camera aspect, then resize without stretching.
    ih, iw = image.shape[1:3]
    if min(ih, iw) < 1:
        raise ValueError('Empty uploaded scene')
    ch = min(ih, max(1, round(iw*h/w)))
    cw = min(iw, max(1, round(ih*w/h)))
    y, x = (ih-ch)//2, (iw-cw)//2
    return resize_image(image[:, y:y+ch, x:x+cw], h, w)


def _depth_mask(result, h, w):
    dep = result['depth'][0].detach().float().cpu()
    ok = torch.isfinite(dep) & (dep > 0)
    if result.get('mask') is not None:
        ok &= result['mask'][0].detach().cpu().bool()
    if dep.shape != (h,w) or ok.shape != (h,w):
        raise ValueError('Unexpected MoGe depth/mask resolution')
    return dep, ok


def _alternate_scene(images, track_data, moge_model, mode, clean_background,
                     h, w, ix, resolution_level, refine_steps, fov_x_degrees,
                     mesh_stride, mesh_edge_threshold, scene_gray, infer, unpack):
    n,H,W = map(int,images.shape[:3])
    uploaded = _uploaded_image(clean_background,h,w) if mode == 'uploaded_scene' else None
    # Estimate the SOURCE camera, never the unrelated uploaded image camera.
    masks = [person_union(track_data,i,h,w,unpack) for i in ix]
    k = max(range(len(ix)),key=lambda i:int((~masks[i]).sum()))
    anchor = ix[k]
    first = infer(moge_model,resize_image(images[anchor:anchor+1],h,w),
                  resolution_level,fov_x_degrees,refine_steps)
    K = first['intrinsics'][0].detach().float().cpu()
    if K.shape != (3,3) or not torch.isfinite(K).all() or K[0,0]<=0 or K[1,1]<=0:
        raise ValueError('MoGe returned invalid perspective intrinsics')
    if fov_x_degrees > 0:
        fx = .5/math.tan(math.radians(fov_x_degrees)/2); fy=fx*w/h
    else:
        fy=float(K[1,1]); fx=fy*h/w
    fov_x=math.degrees(2*math.atan(.5/fx)); fov_y=math.degrees(2*math.atan(.5/fy))
    source_depth, source_valid = _depth_mask(first,h,w)
    good = source_valid & masks[k]
    calibration = [(anchor,torch.where(good,source_depth,torch.inf))] if good.any() else []
    ref_depth = source_depth[good] if good.any() else source_depth[source_valid]
    depth_range = None
    if ref_depth.numel():
        near=max(.001,float(torch.quantile(ref_depth,.01))*.5)
        depth_range=(near,max(near+.01,float(torch.quantile(ref_depth,.99))*1.5))
    if mode == 'uploaded_scene':
        result=infer(moge_model,uploaded,resolution_level,fov_x,refine_steps)
        dep,valid=_depth_mask(result,h,w)
        if not valid.any(): raise ValueError('Uploaded scene has no valid MoGe depth')
        depth=torch.where(valid,dep,torch.inf)
        points=points_from_depth(depth,valid,fy)
        normals=scene_normals(points,valid)
        gray=shade_scene(normals,valid,scene_gray)
        v,f,uv=mesh_arrays(points,valid,mesh_stride,mesh_edge_threshold)
    else:
        depth=torch.full((h,w),torch.inf)
        valid=torch.zeros((h,w),dtype=torch.bool)
        normals=torch.zeros((h,w,3),dtype=torch.float32)
        gray=torch.ones((h,w,3),dtype=torch.float32)
        v=torch.empty((0,3),dtype=torch.float32)
        f=torch.empty((0,3),dtype=torch.long)
        uv=torch.empty((0,2),dtype=torch.float32)
    report={'mode':mode,'scene_mode':mode,'frames':n,'keyframes':[anchor],
            'anchor_frame':anchor,'fov_vertical':fov_y,'fov_horizontal':fov_x,
            'background_coverage':float(valid.float().mean()),'mesh_vertices':len(v),
            'mesh_faces':len(f),'calibration_frames':len(calibration),
            'background_occlusion':False,'independent_scene_depth':mode=='uploaded_scene'}
    scene={'depth':depth,'valid':valid,'normal':normals,'gray':gray,'focal_norm_y':fy,
           'image_size':(H,W),'n_frames':n,'calibration':calibration,'report':report,
           'mesh_vertices':v,'mesh_faces':f,'mesh_uvs':uv,'scene_mode':mode,
           'source_depth_range':depth_range}
    log.info('SAM31PGS Scene: %s',json.dumps(report))
    return scene,gray[None],(v,f,uv),fov_y,json.dumps(report,ensure_ascii=False)


@torch.inference_mode()
def reconstruct(images,track_data,moge_model,scene_long_side=768,keyframe_interval=12,max_keyframes=16,
                resolution_level=7,refine_steps=2,fov_x_degrees=0.,mask_expand=5,min_observations=1,
                max_depth_residual=.18,camera_motion_limit=.02,mesh_stride=2,mesh_edge_threshold=.06,
                scene_gray=.72,clean_background=None,infer=None,unpack=None,motion_check=None,
                scene_mode='original_video'):
    if images.ndim!=4 or images.shape[-1]<3 or len(images)<1: raise ValueError('Expected nonempty video IMAGE batch')
    n,H,W=map(int,images.shape[:3]); h,w=dimensions(H,W,scene_long_side)
    if min(h,w)<8: raise ValueError('Scene resolution is too small')
    validate_track(track_data,n,(H,W)); ix=sample_indices(n,keyframe_interval,max_keyframes)
    infer=infer or native_moge; motion_check=motion_check or camera_motion
    if scene_mode not in ('original_video','uploaded_scene','white_scene'):
        raise ValueError(f'Unknown scene_mode: {scene_mode}')
    if scene_mode != 'original_video':
        return _alternate_scene(images,track_data,moge_model,scene_mode,clean_background,
            h,w,ix,resolution_level,refine_steps,fov_x_degrees,mesh_stride,
            mesh_edge_threshold,scene_gray,infer,unpack)
    samples=[resize_image(images[i:i+1],h,w)[0] for i in ix]
    masks=[person_union(track_data,i,h,w,unpack) for i in ix]; excludes=[dilate(m,mask_expand) for m in masks]
    ref=max(range(len(samples)),key=lambda i:int((~excludes[i]).sum()))
    moves=[]
    for i,img in enumerate(samples):
        if i==ref: continue
        move=motion_check(samples[ref],img,excludes[ref],excludes[i]); moves.append(move)
        if camera_motion_limit>0 and move is not None and move>camera_motion_limit:
            raise ValueError(f'Fixed-camera mode: apparent camera motion at frame {ix[i]} ({move:.3%}). Split the shot or use a fixed camera; disable guard only if verified static.')
    # Recover intrinsics once from the most visible background, then use the same FoV for all keyframes.
    first=infer(moge_model,samples[ref][None],resolution_level,fov_x_degrees,refine_steps)
    K=first['intrinsics'][0].detach().float().cpu()
    if K.shape!=(3,3) or not torch.isfinite(K).all() or K[0,0]<=0 or K[1,1]<=0: raise ValueError('MoGe returned invalid perspective intrinsics')
    if fov_x_degrees>0: fx=.5/math.tan(math.radians(fov_x_degrees)/2); fy=fx*w/h
    else: fy=float(K[1,1]);fx=fy*h/w
    fov_x=math.degrees(2*math.atan(.5/fx)); fov_y=math.degrees(2*math.atan(.5/fy))
    depths=[]; valids=[]; raw_valid=[]
    for i,img in enumerate(samples):
        # First auto-FOV result is already consistent with recovered square-pixel intrinsics.
        result=first if i==ref else infer(moge_model,img[None],resolution_level,fov_x,refine_steps)
        dep=result['depth'][0].detach().float().cpu(); ok=result.get('mask')
        ok=(torch.isfinite(dep)&(dep>0)) if ok is None else (ok[0].detach().cpu().bool()&torch.isfinite(dep)&(dep>0))
        if dep.shape!=(h,w) or ok.shape!=(h,w): raise ValueError('Unexpected MoGe depth/mask resolution')
        depths.append(dep);raw_valid.append(ok);valids.append(ok&~excludes[i]);log.info('SAM31PGS MoGe keyframe %d/%d',i+1,len(samples))
    depth,valid,scales,accepted,anchor,support=fuse_depth(depths,valids,max_depth_residual,min_observations)
    points=points_from_depth(depth,valid,fy); normals=scene_normals(points,valid); gray=shade_scene(normals,valid,scene_gray)
    v,f,uv=mesh_arrays(points,valid,mesh_stride,mesh_edge_threshold)
    # Store only sampled observed human depths for global body-to-scene scale calibration.
    calibration=[]
    for i in accepted:
        if ix[i]<0: continue
        good=raw_valid[i]&masks[i]
        if good.any(): calibration.append((ix[i],torch.where(good,depths[i]*scales[i],torch.inf)))
    report={'mode':'fixed_camera_2.5d','scene_mode':'original_video','background_occlusion':True,'frames':n,'keyframes':ix,'accepted_keyframes':[ix[i] for i in accepted],
        'anchor_frame':ix[anchor],'depth_scale_factors':scales,'fov_vertical':fov_y,'fov_horizontal':fov_x,
        'background_coverage':float(valid.float().mean()),'camera_motion_measured':sum(x is not None for x in moves),
        'camera_motion_unknown':sum(x is None for x in moves),'max_camera_motion':max((x for x in moves if x is not None),default=None),
        'mesh_vertices':len(v),'mesh_faces':len(f),'calibration_frames':len(calibration)}
    if len(accepted)<len(samples): log.warning('SAM31PGS: rejected %d depth keyframes',len(samples)-len(accepted))
    if report['camera_motion_unknown']: log.warning('SAM31PGS: fixed camera not verified for %d keyframes (low texture or insufficient matches)',report['camera_motion_unknown'])
    log.info('SAM31PGS Scene: %s',json.dumps(report))
    scene={'depth':depth,'valid':valid,'normal':normals,'gray':gray,'focal_norm_y':fy,'image_size':(H,W),'n_frames':n,
           'calibration':calibration,'report':report,'mesh_vertices':v,'mesh_faces':f,'mesh_uvs':uv,'scene_mode':'original_video'}
    return scene,gray[None],(v,f,uv),fov_y,json.dumps(report,ensure_ascii=False)


def compose_visibility(body_mask, body_z, scene_z, scene_valid, scale, bias):
    bz=body_z*scale
    visible=body_mask & (~scene_valid | (bz<=scene_z+bias))
    return visible,torch.where(visible,bz,scene_z),visible|scene_valid


def depth_visual(z,valid,near,far):
    value=(1/z.clamp_min(.001)-1/far)/max(1/near-1/far,1e-6)
    return torch.where(valid,value.clamp(0,1),0.)[...,None].expand(-1,-1,3)


def resized_scene(scene,h,w,device):
    def res(x):
        if x.ndim==2: return F.interpolate(x[None,None].float(),(h,w),mode='nearest')[0,0].to(device)
        return F.interpolate(x.movedim(-1,0)[None],(h,w),mode='nearest')[0].movedim(0,-1).to(device)
    return res(scene['depth']),res(scene['valid'])>.5,res(scene['gray']),res(scene['normal'])


def frame_people(pose,packed,override,frame,focal,source_focal):
    persons=pose['frames'][frame]
    slots=torch.where(override[frame])[0].tolist() if override is not None else R.active_slots(packed,frame,len(persons))
    people=[]
    for i in slots:
        p=persons[i]; old=float(torch.as_tensor(p.get('focal_length',source_focal)).reshape(-1)[0])
        if not math.isfinite(old) or abs(old/source_focal-1)>.05:
            raise ValueError('Body and scene camera differ by >5%. Connect scene fov to SAM3D prediction and rerun.')
        people.append(dict(p,focal_length=focal))
    return people,slots


def estimate_scale(scene,pose,packed,override,colors,r,faces,device):
    h,w=scene['depth'].shape; source_focal=scene['focal_norm_y']*pose['image_size'][0];focal=scene['focal_norm_y']*h
    estimates=[]; n_pixels=0
    for frame,ref in scene['calibration']:
        people,slots=frame_people(pose,packed,override,frame,focal,source_focal)
        _,mask,z=R._mesh_id(r,people,slots,colors,faces,h,w,device)
        ref=ref.to(device); use=mask&torch.isfinite(ref)&torch.isfinite(z)&(z>.05)&(ref>.05)
        if int(use.sum())<32: continue
        ratio=(ref[use]/z[use]).log();med=torch.quantile(ratio,.5);mad=torch.quantile((ratio-med).abs(),.75)
        if float(mad)>.30: continue
        estimates.append(float(med));n_pixels+=int(use.sum())
    if not estimates: return None,0,n_pixels
    med=float(np.median(estimates)); scale=math.exp(med)
    if not .1<=scale<=10 or float(np.median(np.abs(np.asarray(estimates)-med)))>.25: return None,len(estimates),n_pixels
    return scale,len(estimates),n_pixels


@torch.inference_mode()
def render_joint(pose_data,track_data,scene_data,color_hex_list=R.PALETTE,tint_strength=.5,render_long_side=768,
                 scale_mode='auto',manual_body_scale=1.,occlusion_bias=.03,output_geometry=False,output_device='cpu',
                 overlap_mode='off',front_order=''):
    scene=scene_data; frames=pose_data['frames']; B=len(frames);H,W=map(int,pose_data['image_size'])
    scene_mode=scene.get('scene_mode','original_video')
    scene_occlusion=scene_mode=='original_video'
    scale_fallback=False
    if B!=scene['n_frames'] or (H,W)!=tuple(scene['image_size']): raise ValueError('Scene, body poses and tracking must originate from the same fixed-camera clip')
    validate_track(track_data,B,(H,W));packed,count=R.track_slots(pose_data,track_data)
    if packed is None or packed is False: raise ValueError('Joint render requires the original nonempty SAM3 tracking data')
    override=pose_data.get('pgs_render_active')
    if override is not None:
        from .temporal_stabilizer import packed_activity
        raw=torch.from_numpy(packed_activity(packed));override=torch.as_tensor(override,dtype=torch.bool,device='cpu')
        expected=pose_data.get('pgs_original_active')
        if expected is None or override.shape!=raw.shape or not torch.equal(raw,torch.as_tensor(expected,dtype=torch.bool,device='cpu')): raise ValueError('Stabilized visibility differs from original track')
    h,w=dimensions(H,W,render_long_side);r,mm,cu=R._native();device=mm.get_torch_device();dst=torch.device('cpu') if output_device=='cpu' else mm.intermediate_device()
    colors8=R.palette_for(color_hex_list,count);colors=torch.tensor(colors8,device=device,dtype=torch.float32).reshape(-1,3)/255
    cache={};faces=r._faces_to_device(pose_data['faces'],device,cache)
    if scale_mode=='auto':
        scale,cal_frames,cal_pixels=estimate_scale(scene,pose_data,packed,override,colors,r,faces,device)
        if scale is None:
            if scene_occlusion:
                raise ValueError('Automatic body/scene depth calibration has insufficient reliable overlap. Use scale_mode=manual with a measured scale; check tracking/FoV.')
            scale=1.; scale_fallback=True
            log.warning('SAM31PGS: no reliable source calibration; use native body depth scale (no background occlusion)')
    else: scale=float(manual_body_scale);cal_frames=cal_pixels=0
    if not math.isfinite(scale) or scale<=0: raise ValueError('Body depth scale must be positive')
    sz,sv,sg,sn=resized_scene(scene,h,w,device);source_focal=scene['focal_norm_y']*H;focal=scene['focal_norm_y']*h
    finite=sz[sv]
    if finite.numel():
        near=max(.001,float(torch.quantile(finite,.01))*.5);far=max(near+.01,float(torch.quantile(finite,.99))*1.5)
    else:
        near,far=scene.get('source_depth_range') or (.1,100.)
    # Uploaded depth is not metrically registered to source body depth.
    # Render people in front; retain independent scene depth outside the silhouettes.
    sn_encoded=(sn*sn.new_tensor([1.,-1.,-1.])*.5+.5).clamp(0,1);sn_encoded=torch.where(sv[...,None],sn_encoded,0.)
    # Preallocate only selected geometry channels; stable clip-wide depth display scale.
    log.info('SAM31PGS Joint render output: %.2f GiB',B*h*w*(16 if output_geometry else 10)*4/1024**3)
    white=torch.empty((B,h,w,3),device=dst);color=torch.empty_like(white);ids=torch.empty_like(white);masks=torch.empty((B,h,w),device=dst)
    depth=torch.empty_like(white) if output_geometry else None;normal=torch.empty_like(white) if output_geometry else None
    pbar=cu.ProgressBar(B)
    order=overlap.order_for(frames,packed,override,front_order) if overlap_mode=='separate' else []
    for frame in range(B):
        if hasattr(mm,'throw_exception_if_processing_interrupted'): mm.throw_exception_if_processing_interrupted()
        people,slots=frame_people(pose_data,packed,override,frame,focal,source_focal)
        rgb,bm,bz,grey,bn=overlap.layers(r,pose_data,people,slots,colors,faces,h,w,device,cache,
            output_geometry,R._mesh_id,overlap_mode,order,packed,frame)
        if scene_occlusion:
            visible,z,valid=compose_visibility(bm,bz,sz,sv,scale,occlusion_bias)
        else:
            visible=bm; z=torch.where(bm,bz*scale,sz); valid=bm|sv
        a=visible[...,None]
        white[frame].copy_(torch.where(a,grey,sg).clamp(0,1));color[frame].copy_(torch.where(a,grey*(1-tint_strength)+rgb*tint_strength,sg).clamp(0,1));ids[frame].copy_(torch.where(a,rgb,0.));masks[frame].copy_(visible)
        if output_geometry:
            depth[frame].copy_(depth_visual(z,valid,near,far));normal[frame].copy_(torch.where(a,bn,sn_encoded))
        pbar.update(1)
    mapping=json.dumps({'source':'sam3_track_slot','background':'#000000','objects':[{'index':i,'color':'#%02X%02X%02X'%c} for i,c in enumerate(colors8)]})
    report=json.dumps({'scene_mode':scene_mode,'background_occlusion':scene_occlusion,'scale_fallback':scale_fallback,'independent_scene_depth':scene_mode=='uploaded_scene','overlap_mode':overlap_mode,'front_order':order,'body_to_scene_scale':scale,'scale_mode':scale_mode,'calibration_frames':cal_frames,'calibration_pixels':cal_pixels,'depth_near':near,'depth_far':far,'unknown_background':'does_not_occlude','scene_coverage':scene['report']['background_coverage']})
    log.info('SAM31PGS Joint Render: %s',report)
    return white,color,ids,masks,depth,normal,mapping,report


def I(default,lo,hi,step=1): return ('INT',{'default':default,'min':lo,'max':hi,'step':step})
def D(default,lo,hi,step=.01): return ('FLOAT',{'default':default,'min':lo,'max':hi,'step':step})


class SAM31PGSSceneReconstruction:
    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{'images':('IMAGE',),'track_data':('SAM3_TRACK_DATA',),'moge_model':('MOGE_MODEL',),
            'scene_long_side':I(768,128,2048,32),'keyframe_interval':I(12,1,240),'max_keyframes':I(16,2,64),
            'resolution_level':I(7,0,9),'refine_steps':I(2,0,8),'fov_x_degrees':D(0.,0.,170.,.1),'mask_expand':I(5,0,64),
            'min_observations':I(1,1,64),'max_depth_residual':D(.18,.01,1.),'camera_motion_limit':D(.02,0.,.5,.005),
            'mesh_stride':I(2,1,8),'mesh_edge_threshold':D(.06,.005,1.,.005),'scene_gray':D(.72,0.,1.)},
            'optional':{'clean_background':('IMAGE',),
                        'scene_mode':(['original_video','uploaded_scene','white_scene'],{'default':'original_video'})}}
    RETURN_TYPES=(SCENE,'IMAGE','MESH','FLOAT','STRING');RETURN_NAMES=('scene_data','scene_model','scene_mesh','fov','scene_report')
    FUNCTION='run';CATEGORY='PGS/SAM3.1';DESCRIPTION='Original video geometry, independent uploaded scene gray model, or white backdrop. Feed vertical fov to SAM3D Body. White mode returns no scene mesh.'
    def run(self,**kwargs):
        from comfy_api.latest import Types
        scene,img,(v,f,uv),fov,report=reconstruct(**kwargs)
        mesh=Types.MESH(vertices=v[None],faces=f[None],uvs=uv[None],texture=None) if len(f) else None
        return scene,img,mesh,fov,report


class SAM31PGSHumanSceneRender:
    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{'pose_data':('MHR_POSE_DATA',),'track_data':('SAM3_TRACK_DATA',),'scene_data':(SCENE,),
            'color_hex_list':('STRING',{'default':R.PALETTE}),'tint_strength':D(.5,0.,1.,.05),'render_long_side':I(768,128,2048,32),
            'scale_mode':(['auto','manual'],),'manual_body_scale':D(1.,.01,100.,.01),'occlusion_bias':D(.03,0.,1.,.005),
            'output_geometry':('BOOLEAN',{'default':False}),'output_device':(['cpu','intermediate'],)},'optional':overlap.options()}
    RETURN_TYPES=('IMAGE','IMAGE','IMAGE','MASK','IMAGE','IMAGE','STRING','STRING')
    RETURN_NAMES=('combined_white_model','combined_color_model','id_map','person_mask','combined_depth','combined_normal','id_mapping_json','render_report')
    FUNCTION='run';CATEGORY='PGS/SAM3.1';DESCRIPTION='Joint fixed-camera body and background render with clip-wide depth calibration and per-pixel occlusion. Depth/normal are None when disabled.'
    def run(self,**kwargs):return render_joint(**kwargs)


NODE_CLASS_MAPPINGS={'SAM31PGSSceneReconstruction':SAM31PGSSceneReconstruction,'SAM31PGSHumanSceneRender':SAM31PGSHumanSceneRender}
NODE_DISPLAY_NAME_MAPPINGS={'SAM31PGSSceneReconstruction':'SAM31 Scene Reconstruction (PGS)','SAM31PGSHumanSceneRender':'SAM31 Human Scene Render (PGS)'}
