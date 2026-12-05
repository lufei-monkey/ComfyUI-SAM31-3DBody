"""Native SAM3D mesh renderer, ComfyUI 0.45.0 API target.
Track slot IDs are stable only within the same SAM3 tracking result.
"""
import logging
import re
import json
import torch
import torch.nn.functional as F

log = logging.getLogger("SAM31PGS")
PALETTE = "#0000FF, #FF0000, #00FF00, #800080, #00FFFF, #FFFF00"


def palette_for(text, count):
    """Unique nonblack RGB colors; deterministic extension past user palette."""
    colors = []
    for token in text.split(','):
        h = token.strip().lstrip('#')
        if not h:
            continue
        if not re.fullmatch(r'[0-9a-fA-F]{6}', h):
            raise ValueError(f"Invalid RGB hex color: {token!r}")
        rgb = tuple(int(h[i:i+2], 16) for i in (0, 2, 4))
        if rgb == (0, 0, 0) or rgb in colors:
            raise ValueError("ID colors must be unique and nonblack (black is background)")
        colors.append(rgb)
    k = 1
    while len(colors) < count:
        code = (k * 0x9E3779) & 0xFFFFFF
        rgb = (code >> 16, (code >> 8) & 255, code & 255)
        if rgb != (0, 0, 0) and rgb not in colors:
            colors.append(rgb)
        k += 1
    return colors[:count]


def track_slots(pose_data, track_data):
    """Validate native SAM3D's one-person-per-track-slot contract."""
    frames = pose_data['frames']
    if track_data is None:
        return None, max((len(p) for p in frames), default=0)
    if 'orig_size' in track_data and tuple(track_data['orig_size']) != tuple(pose_data['image_size']):
        raise ValueError('SAM3 track resolution differs from original pose resolution')
    packed = track_data.get('packed_masks')
    if packed is None:
        if int(track_data.get('n_frames', len(frames))) != len(frames):
            raise ValueError('SAM3 track and pose frame counts differ')
        # Native Predict can fall back to a full-frame person on empty tracking.
        return False, 0
    if packed.ndim < 3 or packed.shape[0] != len(frames):
        raise ValueError('SAM3 track and pose frame counts differ; connect the same full clip')
    count = int(packed.shape[1])
    if count == 0:
        return False, 0
    if any(len(f) != count for f in frames):
        raise ValueError('Pose person count differs from SAM3 track slots; use native Predict with this track_data, and preserve slot order')
    return packed, count


def active_slots(packed, frame, count):
    if packed is False:
        return []
    if packed is None:
        return list(range(count))
    # A packed all-zero mask means this object is absent. No full mask unpack needed.
    return torch.where(packed[frame].reshape(count, -1).ne(0).any(dim=1))[0].cpu().tolist()


def _common_inputs():
    return {
        'pose_data': ('MHR_POSE_DATA',),
        'color_hex_list': ('STRING', {'default': PALETTE, 'multiline': False}),
        'tint_strength': ('FLOAT', {'default': 0.5, 'min': 0.0, 'max': 1.0, 'step': 0.05}),
        'width': ('INT', {'default': 0, 'min': 0, 'max': 8192}),
        'height': ('INT', {'default': 0, 'min': 0, 'max': 8192}),
    }


def _native():
    try:
        from comfy_extras.sam3d_body import rasterizer as r
        import comfy.model_management as mm
        import comfy.utils as cu
        return r, mm, cu
    except ImportError as e:
        raise RuntimeError('Native SAM3D Body is required (target ComfyUI 0.45.0).') from e


def _background_frame(background, f, H, W, device):
    if background is None:
        return torch.zeros((H, W, 3), device=device, dtype=torch.float32)
    if background.ndim != 4 or background.shape[-1] != 3 or background.shape[0] == 0:
        raise ValueError('background must be nonempty IMAGE [B,H,W,3]')
    bg = background[min(f, len(background)-1)].to(device=device, dtype=torch.float32)
    if bg.shape[:2] != (H, W):
        bg = F.interpolate(bg.permute(2,0,1)[None], (H,W), mode='bilinear', align_corners=False)[0].permute(1,2,0)
    return bg


def _mesh_id(r, people, slots, colors, faces, H, W, device):
    """Per-pixel z-buffer ID pass using the same native geometry projection."""
    z = torch.full((H*W,), float('inf'), device=device, dtype=torch.float32)
    rgb = torch.zeros((H*W,3), device=device, dtype=torch.float32)
    mask = torch.zeros(H*W, device=device, dtype=torch.bool)
    # Same order as native renderer; tie handling follows native z-buffer.
    order = sorted(range(len(people)), key=lambda i: -float(torch.as_tensor(people[i]['pred_cam_t']).reshape(-1)[2]))
    for i in order:
        person = people[i]
        verts = torch.as_tensor(person['pred_vertices'], device=device, dtype=torch.float32).reshape(-1,3)
        cam = torch.as_tensor(person['pred_cam_t'], device=device, dtype=torch.float32).reshape(1,3)
        focal = float(torch.as_tensor(person.get('focal_length',5000.0)).reshape(-1)[0])
        col = colors[slots[i]]
        def shade(fi, bary, col=col):
            return col.expand(fi.shape[0],3)
        r._rasterize_person(verts + cam, faces, focal, W, H, z, rgb, mask, shade)
    return rgb.reshape(H,W,3), mask.reshape(H,W), z.reshape(H,W)


def _depth_map(z, mask):
    if not mask.any():
        return torch.zeros_like(z)[...,None].expand(-1,-1,3)
    lo, hi = z[mask].amin(), z[mask].amax()
    out = torch.where(mask, 1.0 - (z-lo)/(hi-lo).clamp_min(1e-6), 0.0)
    return out[...,None].expand(-1,-1,3)


@torch.inference_mode()
def render_channels(pose_data, color_hex_list=PALETTE, tint_strength=0.5, width=0, height=0,
                    background=None, track_data=None, output_geometry=False,
                    output_device='cpu', strict_ids=True):
    r, mm, cu = _native()
    H0,W0 = map(int,pose_data['image_size'])
    H,W = int(height or H0),int(width or W0)
    if min(H,W) < 1 or max(H,W) > 8192:
        raise ValueError('Invalid output dimensions')
    frames = pose_data['frames']
    if not frames:
        raise ValueError('pose_data contains no frames')
    if strict_ids and track_data is None and any(len(f)>1 for f in frames):
        raise ValueError('For multi-person stable IDs, connect the same SAM3 track_data used by native Predict; or disable strict_ids for index-only preview')
    packed, count = track_slots(pose_data,track_data)
    # A stabilized pose may reconstruct short missing slots. Keep source masks
    # unchanged, but render repaired geometry using the explicit visibility map.
    override = pose_data.get('pgs_render_active')
    if override is not None:
        from .temporal_stabilizer import packed_activity
        if packed is None or packed is False:
            raise ValueError('Stabilized poses require the original SAM3 track_data')
        raw = torch.from_numpy(packed_activity(packed))
        expected = pose_data.get('pgs_original_active')
        override = torch.as_tensor(override, dtype=torch.bool, device='cpu')
        if expected is None or not torch.equal(raw, torch.as_tensor(expected, dtype=torch.bool, device='cpu')) or override.shape != raw.shape:
            raise ValueError('Stabilized visibility must match the original full SAM3 clip')
    if track_data is None and count > 1:
        log.warning('No SAM3 track_data: person colors are list indices, not tracked identities')
    device = mm.get_torch_device()
    dst = torch.device('cpu') if output_device == 'cpu' else mm.intermediate_device()
    colors8 = palette_for(color_hex_list,count)
    colors = torch.tensor(colors8, dtype=torch.float32, device=device).reshape(-1,3)/255.0
    cache = {}
    if not hasattr(r,'_rasterize_person') or not hasattr(r,'_faces_to_device'):
        raise RuntimeError('Unsupported native SAM3D rasterizer API; use ComfyUI 0.45.0 compatible build')
    faces = r._faces_to_device(pose_data['faces'],device,cache)
    # Allocate final tensors once, avoiding stack() and GPU retention of every frame.
    B=len(frames)
    gib = B*H*W*(16 if output_geometry else 10)*4/(1024**3)
    log.info("SAM31PGS: %d frames, %dx%d, output allocation %.2f GiB on %s", B,W,H,gib,dst)
    white = torch.empty((B,H,W,3),dtype=torch.float32,device=dst)
    colored = torch.empty_like(white)
    ids = torch.empty_like(white)
    masks = torch.empty((B,H,W),dtype=torch.float32,device=dst)
    depth = torch.empty_like(white) if output_geometry else None
    normal = torch.empty_like(white) if output_geometry else None
    pbar=cu.ProgressBar(B)
    for f, persons in enumerate(frames):
        if hasattr(mm,'throw_exception_if_processing_interrupted'):
            mm.throw_exception_if_processing_interrupted()
        slots=(torch.where(override[f])[0].tolist() if override is not None
               else active_slots(packed,f,len(persons)))
        people=[persons[i] for i in slots]
        frame_pose=dict(pose_data,frames=[people])
        rgb,mask,z=_mesh_id(r,people,slots,colors,faces,H,W,device)
        grey=r.render_pose_data_torch(frame_pose,0,W,H,composite='mesh_only',shader_preset='default',base_color=(0.78,0.78,0.78),person_brightness_falloff=1.0,cache=cache).to(device=device,dtype=torch.float32)
        # Pure neutral shaded mesh, black outside. Colored output alone uses optional background.
        a=mask[...,None]
        grey=torch.where(a,grey,0.0)
        bg=_background_frame(background,f,H,W,device)
        tint=grey*(1-float(tint_strength))+rgb*float(tint_strength)
        white[f].copy_(grey.clamp(0,1)); colored[f].copy_(torch.where(a,tint,bg).clamp(0,1))
        ids[f].copy_(rgb); masks[f].copy_(mask)
        if output_geometry:
            depth[f].copy_(_depth_map(z,mask))
            n=r.render_pose_data_torch(frame_pose,0,W,H,composite='mesh_only',shader_preset='normals',person_brightness_falloff=1.0,cache=cache).to(device=device,dtype=torch.float32)
            normal[f].copy_(torch.where(a,n,0.0).clamp(0,1))
        pbar.update(1)
    mapping=json.dumps({'source':'sam3_track_slot' if track_data is not None else 'frame_list_index', 'background':'#000000', 'objects':[{'index':i,'color':'#%02X%02X%02X'%c} for i,c in enumerate(colors8)]},ensure_ascii=False)
    return white,colored,ids,masks,depth,normal,mapping


class SAM31PGSMultiChannelRender:
    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{**_common_inputs(), 'output_geometry':('BOOLEAN',{'default':False}), 'output_device':(['cpu','intermediate'],), 'strict_ids':('BOOLEAN',{'default':True})}, 'optional':{'background':('IMAGE',), 'track_data':('SAM3_TRACK_DATA',)}}
    RETURN_TYPES=('IMAGE','IMAGE','IMAGE','MASK','IMAGE','IMAGE','STRING')
    RETURN_NAMES=('white_model','color_model','id_map','person_mask','depth','normal','id_mapping_json')
    FUNCTION='render'
    CATEGORY='PGS/SAM3.1'
    DESCRIPTION='Multi-channel SAM3D mesh renderer. Connect the same whole-clip SAM3 track_data as Predict; depth normalized per frame. Geometry outputs are None when disabled.'
    def render(self, **kwargs):
        return render_channels(**kwargs)


class SAM3DBody_CustomColorRender:
    @classmethod
    def INPUT_TYPES(cls):
        return {'required':_common_inputs(), 'optional':{'background':('IMAGE',)}}
    RETURN_TYPES=('IMAGE',)
    RETURN_NAMES=('image',)
    FUNCTION='execute'
    CATEGORY='image/detection'
    @classmethod
    def execute(cls, pose_data, color_hex_list, tint_strength=0.5, background=None, width=0, height=0):
        import comfy.model_management
        import comfy.utils
        from comfy_extras.sam3d_body.rasterizer import render_pose_data_torch as render_pose_data
        native_H, native_W = pose_data["image_size"]
        W = int(width) if width > 0 else native_W
        H = int(height) if height > 0 else native_H

        # 解析颜色列表
        hex_list = [c.strip() for c in color_hex_list.split(",")]
        colors = []
        for h in hex_list:
            h = h.lstrip('#')
            if len(h) == 6:
                colors.append(torch.tensor([int(h[i:i+2], 16) / 255.0 for i in (0, 2, 4)], dtype=torch.float32))
            else:
                colors.append(torch.tensor([0.5, 0.5, 0.5], dtype=torch.float32))
        
        if not colors:
            colors.append(torch.tensor([0.5, 0.5, 0.5], dtype=torch.float32))

        frames = pose_data["frames"]
        B = len(frames)
        if B == 0:
            return (torch.zeros(1, H, W, 3),)

        out_device = comfy.model_management.intermediate_device()
        out_dtype = comfy.model_management.intermediate_dtype()
        
        # 准备背景
        bg_t = None if background is None else background.to(device=out_device, dtype=out_dtype)
        if bg_t is not None and tuple(bg_t.shape[1:3]) != (H, W):
            bg_t = comfy.utils.common_upscale(bg_t.movedim(-1, 1), W, H, "bilinear", "disabled").movedim(1, -1)

        frames_out = []
        cache = {}
        for f in range(B):
            frame_img = torch.zeros((H, W, 3), device=out_device, dtype=out_dtype) if bg_t is None else bg_t[min(f, bg_t.shape[0] - 1)].clone()
            
            persons = frames[f]
            
            # 按深度排序，解决遮挡问题
            def get_depth(p):
                cam_t = p.get("pred_cam_t")
                if cam_t is not None:
                    return float(cam_t[2]) 
                return 0.0

            indexed_persons = list(enumerate(persons))
            persons_sorted = sorted(indexed_persons, key=lambda x: get_depth(x[1]), reverse=True)
            
            for original_idx, person in persons_sorted:
                single_pose = {
                    "frames": [[person]],
                    "faces": pose_data["faces"],
                    "image_size": pose_data["image_size"],
                    "canonical_colors": pose_data.get("canonical_colors"),
                    "hand_vert_mask": pose_data.get("hand_vert_mask"),
                }
                
                # 1. 渲染原味灰度模型
                grey_img = render_pose_data(single_pose, frame_idx=0, W=W, H=H, background=None, composite="mesh_only", opacity=1.0, shader_preset="default", cache=cache)
                grey_img = grey_img.to(device=out_device, dtype=out_dtype)
                
                # 2. 渲染剪影蒙版
                mask_img = render_pose_data(single_pose, frame_idx=0, W=W, H=H, background=None, composite="silhouette", cache=cache)
                mask_img = mask_img.to(device=out_device, dtype=out_dtype)
                mask = (mask_img.sum(dim=-1, keepdim=True) > 0.01).float()

                # 3. 叠一层淡淡的颜色
                color_rgb = colors[original_idx % len(colors)].to(device=out_device, dtype=out_dtype)
                
                # 核心公式：混合灰模和纯色。
                colored_img = grey_img * (1.0 - tint_strength) + color_rgb * tint_strength
                
                # 4. 融合到背景
                frame_img = colored_img * mask + frame_img * (1.0 - mask)

            frames_out.append(frame_img)

        out_image = torch.stack(frames_out, dim=0)
        return (out_image,)


NODE_CLASS_MAPPINGS={
    'SAM3DBody_CustomColorRender':SAM3DBody_CustomColorRender,
    'SAM31PGSMultiChannelRender':SAM31PGSMultiChannelRender,
}
NODE_DISPLAY_NAME_MAPPINGS={
    'SAM3DBody_CustomColorRender':'Render SAM3D Body (Custom Color ID)',
    'SAM31PGSMultiChannelRender':'SAM3.1 + 3D Body Multi-Channel Render (PGS)',
}
