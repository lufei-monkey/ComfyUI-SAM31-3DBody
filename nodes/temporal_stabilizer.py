"""ID-aware offline stabilization for native SAM3D Body pose data (ComfyUI 0.45).

No image blending or tracker mutation. Rebuild the actual mesh from filtered MHR
parameters. A separate visibility override is consumed by the PGS renderer.
"""
import logging
import numpy as np
import torch

log = logging.getLogger('SAM31PGS')
PARAMS = ('global_rot', 'body_pose_params', 'hand_pose_params', 'shape_params',
          'scale_params', 'expr_params', 'pred_cam_t', 'focal_length')
ACTIVE = 'pgs_render_active'
RAW_ACTIVE = 'pgs_original_active'


def packed_activity(packed):
    if packed is None or packed.ndim < 3 or not packed.shape[1]:
        raise ValueError('Temporal Stabilizer requires nonempty SAM3 track slots')
    n, k = packed.shape[:2]
    if n == 0:
        return np.zeros((0,k),dtype=bool)
    return np.concatenate([part.reshape(len(part),k,-1).ne(0).any(-1).cpu().numpy()
                           for part in packed.split(32,dim=0)],axis=0)


def shot_ranges(n, images=None, threshold=0.32, cut_frames=''):
    cuts = {0, n}
    for value in cut_frames.split(','):
        if value.strip():
            i = int(value.strip())
            if not 0 < i < n:
                raise ValueError(f'Cut frame {i} must be inside the clip')
            cuts.add(i)
    if images is not None:
        if len(images) != n or images.ndim != 4 or images.shape[-1] < 3:
            raise ValueError('images must be the original full clip matching pose_data')
        if threshold > 0:
            # Sample a small grid, avoiding a full-resolution second video allocation.
            prev = None
            for i in range(n):
                current = torch.nn.functional.adaptive_avg_pool2d(
                    images[i, ..., :3].permute(2, 0, 1)[None].float(), (32, 32))[0].cpu()
                if prev is not None and float((current-prev).abs().mean()) >= threshold:
                    cuts.add(i)
                prev = current
    points = sorted(cuts)
    return list(zip(points[:-1], points[1:]))


def valid_pose(p):
    try:
        vals = [np.asarray(p[k], dtype=np.float32) for k in PARAMS]
        return (all(v.size and np.isfinite(v).all() for v in vals)
                and vals[0].size == 3 and vals[1].size >= 130
                and vals[-2].size == 3 and vals[-2].reshape(-1)[2] > 0.05
                and vals[-1].size == 1 and float(vals[-1].reshape(-1)[0]) > 0)
    except (KeyError, TypeError, ValueError):
        return False


def angle_delta(a, b):
    return (b-a+np.pi) % (2*np.pi)-np.pi


def blend_param(key, a, b, w):
    a, b = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    out = a + (b-a)*w
    if key == 'global_rot':
        out = a + angle_delta(a, b)*w
    elif key == 'body_pose_params':
        out[..., :124] = a[..., :124] + angle_delta(a[..., :124], b[..., :124])*w
    return np.asarray(out, dtype=np.float32)


def camera_distance(a, b):
    a, b = np.asarray(a).reshape(3), np.asarray(b).reshape(3)
    return float(np.linalg.norm(a-b)/max(min(a[2], b[2]), 0.05))


def rotation_distance(a, b):
    return float(np.max(np.abs(angle_delta(np.asarray(a), np.asarray(b)))))


def interpolate_pose(a, b, w):
    # Do not pass stale per-frame tracker masks/boxes as reconstructed detections.
    out = dict(a)
    for k in PARAMS:
        out[k] = blend_param(k, a[k], b[k], w)
    out['mask'] = None
    if a.get('bbox') is not None and b.get('bbox') is not None:
        out['bbox'] = blend_param('bbox', a['bbox'], b['bbox'], w)
    for k in ('lhand_bbox', 'rhand_bbox', 'pred_pose_raw'):
        out.pop(k, None)
    out['pgs_interpolated'] = True
    return out


def contiguous(mask, lo, hi):
    i = lo
    while i < hi:
        if not mask[i]:
            i += 1
            continue
        start = i
        while i < hi and mask[i]:
            i += 1
        yield start, i


def smooth_array(values, window, strength, angular=0, gates=None):
    values = np.asarray(values, dtype=np.float32)
    if len(values) < 2 or strength <= 0 or window <= 1:
        return values.copy()
    src = values.copy()
    if angular:
        src[..., :angular] = np.unwrap(src[..., :angular], axis=0)
    dst = src.copy()
    half = window // 2
    sigma = max(window / 4, 0.5)
    for i in range(len(src)):
        a, b = max(0, i-half), min(len(src), i+half+1)
        weights = np.exp(-0.5*((np.arange(a,b)-i)/sigma)**2)
        avg = np.tensordot(weights/weights.sum(), src[a:b], axes=(0,0))
        gain = strength * (1.0 if gates is None else float(gates[i]))
        dst[i] = src[i] + (avg-src[i])*gain
    return dst


def _trajectory_fit(y, weights, lam):
    """Solve (W + lam D2.T D2) x = W y by banded Cholesky, O(T*C)."""
    n = len(y)
    diag = weights.copy()
    diag[:-2] += lam
    diag[1:-1] += 4 * lam
    diag[2:] += lam
    off = np.full(n, -4.0 * lam)
    off[1] = off[-1] = -2.0 * lam
    lower = np.zeros_like(y)
    outer = np.zeros_like(y)
    x = weights * y
    for i in range(n):
        if i >= 2:
            outer[i] = lam / diag[i-2]
            x[i] -= outer[i] * x[i-2]
        if i:
            lower[i] = (off[i] - outer[i] * lower[i-1]) / diag[i-1]
            x[i] -= lower[i] * x[i-1]
        diag[i] = np.sqrt(diag[i] - lower[i]**2 - outer[i]**2)
        x[i] /= diag[i]
    for i in range(n-1, -1, -1):
        if i+1 < n:
            x[i] -= lower[i+1] * x[i+1]
        if i+2 < n:
            x[i] -= outer[i+2] * x[i+2]
        x[i] /= diag[i]
    return x


def stable_trajectory(values, window, strength, angular=0, camera=False,
                      robust=True, rotation_threshold=0):
    """Offline per-channel fit. Preserve constant velocity, including endpoints."""
    src = np.asarray(values, dtype=np.float64)
    if len(src) < 3 or window <= 1 or strength <= 0:
        return src.astype(np.float32)
    y = src.reshape(len(src), -1).copy()
    if angular:
        y[:, :angular] = np.unwrap(y[:, :angular], axis=0)
    if camera:
        y[:, :2] /= y[:, 2:3]
        y[:, 2] = np.log(y[:, 2])
    # window controls the cutoff, not a hard boundary around each sample.
    lam = (window / 5.0)**4 * strength**2
    weights = np.ones_like(y)
    fit = _trajectory_fit(y, weights, lam)
    if robust:
        # Second differences reject constant-speed motion. Only downweight
        # brief reversals, not sustained changes or genuine step transitions.
        d = np.diff(y, axis=0)
        acc = np.diff(d, axis=0)
        noise = np.median(np.abs(acc), axis=0) / 1.65
        limit = np.maximum(3.5 * noise, .002 if camera else .025)
        impulse = (d[1:] * d[:-1] < 0) & (np.abs(d[1:]+d[:-1]) < .45*np.abs(acc))
        err = np.abs(y[1:-1]-fit[1:-1])
        weights[1:-1] = np.where(impulse, np.clip(limit / np.maximum(err, 1e-10), .025, 1), 1)
        fit = _trajectory_fit(y, weights, lam)
    if rotation_threshold > 0:
        # Respond to sustained turns locally without switching off limb smoothing.
        speed = np.abs(np.gradient(fit, axis=0))
        gain = np.clip(speed / np.deg2rad(rotation_threshold), 0., 1.)
        fit += .45 * gain * (y-fit) * weights
    # Ensure a continuous strength dial close to zero.
    fit = y + min(1., strength * 4.) * (fit-y)
    if camera:
        fit[:, 2] = np.exp(np.clip(fit[:, 2], y[:, 2].min(), y[:, 2].max()))
        fit[:, :2] *= fit[:, 2:3]
    return fit.reshape(src.shape).astype(np.float32)


def stabilize_params(pose_data, track_data, images=None, pose_strength=0.8,
                     pose_window=7, camera_strength=0.85, camera_window=9,
                     lock_body_shape=True, lock_body_scale=True, lock_focal_length=True,
                     max_missing_frames=3, repair_tail_frames=1, repair_outliers=True,
                     rotation_threshold=30.0, scene_cut_threshold=0.32, cut_frames='',
                     motion_filter='stable'):
    raw = packed_activity(track_data.get('packed_masks'))
    frames = [[dict(p) for p in f] for f in pose_data['frames']]
    n,k = raw.shape
    if n != len(frames) or any(len(f) != k for f in frames):
        raise ValueError('Pose frame/slot counts must match the same SAM3 tracking result')
    if 'orig_size' in track_data and tuple(track_data['orig_size']) != tuple(pose_data['image_size']):
        raise ValueError('Track and pose resolutions differ')
    if not n:
        raise ValueError('No video frames')
    if pose_window % 2 == 0 or camera_window % 2 == 0:
        raise ValueError('Pose/camera smoothing windows must be odd')
    if images is not None and tuple(images.shape[1:3]) != tuple(pose_data['image_size']):
        raise ValueError('images resolution must match the original pose_data')
    shots = shot_ranges(n, images, scene_cut_threshold, cut_frames)
    active = raw.copy()
    for i,j in zip(*np.where(raw)):
        active[i,j] = valid_pose(frames[i][j])
    original_valid = active.copy()
    gaps = tails = spikes = 0
    for lo,hi in shots:
        # Shared shot focal: prevents each person getting a different camera zoom.
        focal = [float(np.asarray(frames[i][j]['focal_length']).reshape(-1)[0])
                 for i in range(lo,hi) for j in range(k) if original_valid[i,j]]
        focal = float(np.median(focal)) if focal and lock_focal_length else None
        for j in range(k):
            ids = np.flatnonzero(original_valid[lo:hi,j]) + lo
            if not len(ids):
                continue
            # Only bridge bounded gaps of the same tracked slot. Refuse large jumps.
            for a,b in zip(ids[:-1], ids[1:]):
                missing = b-a-1
                if not 0 < missing <= max_missing_frames:
                    continue
                pa,pb = frames[a][j],frames[b][j]
                if camera_distance(pa['pred_cam_t'],pb['pred_cam_t']) > 0.35 or rotation_distance(pa['global_rot'],pb['global_rot']) > np.deg2rad(75):
                    continue
                for i in range(a+1,b):
                    frames[i][j] = interpolate_pose(pa,pb,(i-a)/(b-a))
                    active[i,j] = True
                    gaps += 1
            # Tail repair is intentionally limited to the end of the entire clip,
            # complete tracker dropout, original video available, no detected cut.
            last = int(ids[-1]); missing = hi-last-1
            if (images is not None and hi == n and 0 < missing <= repair_tail_frames
                    and last > lo and original_valid[last-1,j] and not raw[last+1:hi].any()
                    and camera_distance(frames[last-1][j]['pred_cam_t'],frames[last][j]['pred_cam_t']) < 0.12
                    and rotation_distance(frames[last-1][j]['global_rot'],frames[last][j]['global_rot']) < np.deg2rad(25)):
                for i in range(last+1,hi):
                    frames[i][j] = interpolate_pose(frames[last][j],frames[last][j],0.0)
                    active[i,j] = True
                    tails += 1
            for a,b in contiguous(active[:,j],lo,hi):
                # Snapshot before correcting isolated spikes, to avoid cascading fixes.
                snap = [frames[i][j] for i in range(a,b)]
                if repair_outliers:
                    for t in range(1,len(snap)-1):
                        p,c,q = snap[t-1:t+2]
                        cp,cc,cq = (v['pred_cam_t'] for v in (p,c,q))
                        gp,gc,gq = (v['global_rot'] for v in (p,c,q))
                        cam_spike = (camera_distance(cp,cq)<0.08 and min(camera_distance(cp,cc),camera_distance(cc,cq))>0.16)
                        rot_spike = (rotation_distance(gp,gq)<np.deg2rad(15) and min(rotation_distance(gp,gc),rotation_distance(gc,gq))>np.deg2rad(50))
                        bp,bc,bq = (np.asarray(v['body_pose_params'])[...,:124] for v in (p,c,q))
                        rms = lambda x,y: float(np.sqrt(np.mean(angle_delta(x,y)**2)))
                        body_spike = rms(bp,bq)<0.12 and min(rms(bp,bc),rms(bc,bq))>0.32
                        if cam_spike or rot_spike or body_spike:
                            dst = dict(c)
                            keys = (['pred_cam_t'] if cam_spike else []) + (['global_rot'] if rot_spike else []) + (['body_pose_params','hand_pose_params'] if body_spike else [])
                            for key in keys:
                                dst[key] = blend_param(key,p[key],q[key],0.5)
                            frames[a+t][j] = dst
                            spikes += 1
                grots = np.stack([frames[i][j]['global_rot'] for i in range(a,b)])
                gate = np.ones(b-a,dtype=np.float32)
                if motion_filter == 'legacy' and rotation_threshold > 0 and len(grots)>1:
                    rates = np.zeros(len(grots),dtype=np.float32)
                    for t in range(1,len(grots)):
                        rates[t] = rotation_distance(grots[t-1],grots[t])
                    half = pose_window//2
                    for t in range(len(grots)):
                        gate[t] = 1-min(1,float(rates[max(0,t-half):t+half+1].max())/np.deg2rad(rotation_threshold))
                for key,win,strength,angular,gates in (
                    ('global_rot',pose_window,pose_strength,3,gate),
                    ('body_pose_params',pose_window,pose_strength,124,gate),
                    ('hand_pose_params',pose_window,pose_strength,0,gate),
                    ('expr_params',pose_window,pose_strength*0.4,0,gate),
                    ('pred_cam_t',camera_window,camera_strength,0,None),
                ):
                    values = np.stack([frames[i][j][key] for i in range(a,b)])
                    if motion_filter == 'legacy':
                        arr = smooth_array(values,win,strength,angular,gates)
                    else:
                        arr = stable_trajectory(
                            values, win, strength, angular, camera=key=='pred_cam_t',
                            robust=repair_outliers,
                            rotation_threshold=rotation_threshold if key=='global_rot' else 0)

                    for t,i in enumerate(range(a,b)):
                        frames[i][j][key] = arr[t]
            for key,lock in (('shape_params',lock_body_shape),('scale_params',lock_body_scale)):
                if lock:
                    center = np.median(np.stack([pose_data['frames'][i][j][key] for i in ids]),axis=0).astype(np.float32)
                    for i in range(lo,hi):
                        if active[i,j]:
                            frames[i][j][key] = center.copy()
            if focal is not None:
                for i in range(lo,hi):
                    if active[i,j]:
                        frames[i][j]['focal_length'] = np.full_like(np.asarray(frames[i][j]['focal_length'],dtype=np.float32),focal)
    report = dict(motion_filter=motion_filter, frames=n, slots=k, shots=len(shots), cut_frames=[a for a,b in shots if a],
                  invalid_slots=int((raw & ~original_valid).sum()), repaired_gap_slots=gaps,
                  repaired_tail_slots=tails, repaired_spike_slots=spikes,
                  visible_slots=int(active.sum()))
    out = dict(pose_data,frames=frames)
    out[ACTIVE],out[RAW_ACTIVE] = torch.from_numpy(active.copy()),torch.from_numpy(raw.copy())
    return out,report


@torch.inference_mode()
def rebuild_mesh(pose_data, body_model, batch_size=32):
    """Native MHR forward: same Euler parameter layout and Y/Z flip as core.
    Chunk by active frame/person records; never infer absent padded slots.
    """
    import comfy.model_management as mm
    import comfy.utils as cu
    records = [(int(i),int(j)) for i,j in torch.nonzero(pose_data[ACTIVE],as_tuple=False).tolist()]
    if not records:
        return pose_data
    mm.load_model_gpu(body_model)
    head = body_model.model.head_pose
    device = mm.get_torch_device()
    H,W = pose_data['image_size']
    pbar = cu.ProgressBar(len(records))
    for a in range(0,len(records),max(1,int(batch_size))):
        if hasattr(mm,'throw_exception_if_processing_interrupted'):
            mm.throw_exception_if_processing_interrupted()
        sub = records[a:a+max(1,int(batch_size))]
        persons = [pose_data['frames'][i][j] for i,j in sub]
        def stack(key):
            return torch.as_tensor(np.stack([np.asarray(p[key],dtype=np.float32) for p in persons]),device=device,dtype=torch.float32)
        rot = stack('global_rot')
        verts,kp,joints,model_params,rots = head.mhr_forward(
            global_trans=torch.zeros_like(rot),global_rot=rot,
            body_pose_params=stack('body_pose_params'),hand_pose_params=stack('hand_pose_params'),
            scale_params=stack('scale_params'),shape_params=stack('shape_params'),expr_params=stack('expr_params'),
            return_keypoints=True,return_joint_coords=True,return_model_params=True,return_joint_rotations=True)
        verts,kp,joints = (v.float().clone() for v in (verts,kp,joints))
        for v in (verts,kp,joints):
            v[..., [1,2]] *= -1
        xyz = kp + stack('pred_cam_t').reshape(-1,1,3)
        focal = stack('focal_length').reshape(-1,1)
        uv = torch.stack((focal*xyz[...,0]/xyz[...,2].clamp_min(1e-6)+W/2,
                          focal*xyz[...,1]/xyz[...,2].clamp_min(1e-6)+H/2),dim=-1)
        arrays = [v.float().cpu().numpy() for v in (verts,kp,joints,model_params,rots,uv)]
        for t,p in enumerate(persons):
            v,k3,j,mp,r,k2 = (arr[t] for arr in arrays)
            if not all(np.isfinite(x).all() for x in (v,k3,j,mp,r,k2)):
                raise RuntimeError('MHR returned invalid geometry; disable stabilization and inspect model')
            p.update(pred_vertices=v,pred_keypoints_3d=k3[:70],pred_keypoints_2d=k2[:70],
                     pred_face_keypoints_3d=k3[70:],pred_face_keypoints_2d=k2[70:],
                     pred_joint_coords=j,mhr_model_params=mp,pred_global_rots=r)
            # Raw network regression tensor is not reconstructible from Euler edits.
            p.pop('pred_pose_raw',None)
        pbar.update(len(sub))
    return pose_data


class SAM31PGSTemporalStabilizer:
    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{
            'pose_data':('MHR_POSE_DATA',),'track_data':('SAM3_TRACK_DATA',),
            'sam3d_body_model':('SAM3D_BODY_MODEL',),
            'pose_strength':('FLOAT',{'default':0.8,'min':0.0,'max':1.0,'step':0.05}),
            'pose_window':('INT',{'default':7,'min':1,'max':51,'step':2}),
            'camera_strength':('FLOAT',{'default':0.85,'min':0.0,'max':1.0,'step':0.05}),
            'camera_window':('INT',{'default':9,'min':1,'max':51,'step':2}),
            'lock_body_shape':('BOOLEAN',{'default':True}),
            'lock_body_scale':('BOOLEAN',{'default':True}),
            'lock_focal_length':('BOOLEAN',{'default':True}),
            'max_missing_frames':('INT',{'default':3,'min':0,'max':12}),
            'repair_tail_frames':('INT',{'default':1,'min':0,'max':3}),
            'repair_outliers':('BOOLEAN',{'default':True}),
            'rotation_threshold':('FLOAT',{'default':30.0,'min':0.0,'max':90.0,'step':1.0}),
            'scene_cut_threshold':('FLOAT',{'default':0.32,'min':0.0,'max':1.0,'step':0.01}),
            'cut_frames':('STRING',{'default':''}),
            'rebuild_batch_size':('INT',{'default':32,'min':1,'max':128}),
        },'optional':{'images':('IMAGE',), 'motion_filter':(['stable','legacy'], {'default':'stable'})}}
    RETURN_TYPES=('MHR_POSE_DATA','STRING')
    RETURN_NAMES=('pose_data','stability_report')
    FUNCTION='run'
    CATEGORY='PGS/SAM3.1'
    DESCRIPTION='Offline per-ID pose/camera stabilization, shape/scale lock and native mesh rebuild. Connect original images for cut detection/tail repair. Render with the same unmodified SAM3 track_data.'
    def run(self,pose_data,track_data,sam3d_body_model,rebuild_batch_size=32,**kwargs):
        import json
        out,report = stabilize_params(pose_data,track_data,**kwargs)
        rebuild_mesh(out,sam3d_body_model,rebuild_batch_size)
        summary=json.dumps(report,ensure_ascii=False)
        log.info('SAM31PGS Temporal Stabilizer: %s',summary)
        return out,summary


NODE_CLASS_MAPPINGS={'SAM31PGSTemporalStabilizer':SAM31PGSTemporalStabilizer}
NODE_DISPLAY_NAME_MAPPINGS={'SAM31PGSTemporalStabilizer':'SAM3D Body Temporal Stabilizer (PGS)'}
