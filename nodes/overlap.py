"""Optional render-only overlap handling for PGS. Input poses stay immutable."""
import torch
import torch.nn.functional as F
from statistics import median


def options():
    return {'overlap_mode': (['off', 'mask_guard', 'separate'],),
            'front_order': ('STRING', {'default': ''})}


def order_for(frames, packed, override, text):
    """One order per clip avoids changes of ownership due to small Z fluctuations."""
    depths = {}
    if override is not None:
        active = torch.as_tensor(override).cpu()
    elif torch.is_tensor(packed):
        active = torch.stack([x.reshape(len(x), -1).ne(0).any(1) for x in packed]).cpu()
    else:
        active = None
    for f, row in enumerate(frames):
        for slot, p in enumerate(row):
            if active is None or active[f, slot]:
                depths.setdefault(slot, []).append(float(torch.as_tensor(p['pred_cam_t']).reshape(3)[2]))
    auto = sorted(depths, key=lambda k: (median(depths[k]), k))
    manual = [int(v.strip()) for v in text.split(',') if v.strip()]
    if len(set(manual)) != len(manual) or any(k < 0 or k >= max(map(len,frames)) for k in manual):
        raise ValueError('front_order requires unique zero-based track slots, nearest first')
    return manual + [k for k in auto if k not in manual]


def separate(people, slots, order):
    """Non-overlap of camera-Z slabs for intersecting projected bounds.
    Uniform scaling about the optical center preserves the projected vertices.
    This is not a contact simulation. Only the render copies are transformed.
    """
    placed = []
    result = list(people)
    for i in sorted(range(len(people)), key=lambda i: order.index(slots[i]), reverse=True):
        p = people[i]
        cam = torch.as_tensor(p['pred_cam_t'], dtype=torch.float64, device='cpu').reshape(3)
        v = torch.as_tensor(p['pred_vertices'], dtype=torch.float64, device='cpu').reshape(-1,3)+cam
        if not torch.isfinite(v).all() or v[:,2].min() <= 0:
            raise ValueError('Mesh crosses the camera plane. Check pose or use mask_guard.')
        xy = v[:,:2]/v[:,2:] * float(torch.as_tensor(p['focal_length']).reshape(-1)[0])
        lo,hi = xy.amin(0),xy.amax(0)
        near,far = float(v[:,2].min()),float(v[:,2].max())
        factor = 1.
        for a,b,z in placed:
            if bool(((hi >= a) & (b >= lo)).all()):
                factor = min(factor, z*.9999/far)
        if factor < 1:
            def scaled(x):
                return x*factor if torch.is_tensor(x) else (torch.as_tensor(x,dtype=torch.float32)*factor).numpy()
            result[i] = dict(p, pred_vertices=scaled(p['pred_vertices']), pred_cam_t=scaled(p['pred_cam_t']))
        placed.append((lo,hi,near*factor))
    return result


def owners(packed, frame, slots, h, w, device, unpack=None):
    if not torch.is_tensor(packed):
        raise ValueError('mask_guard needs SAM3 track_data from this clip')
    if unpack is None:
        from comfy.ldm.sam3.tracker import unpack_masks
        unpack = unpack_masks
    masks = unpack(packed[frame,slots].contiguous().cpu()).to(device=device,dtype=torch.float32)
    if masks.ndim != 3 or masks.shape[0] != len(slots):
        raise ValueError('Unexpected SAM3 mask layout')
    masks = F.interpolate(masks[:,None],(h,w),mode='nearest')
    # Require a majority in a small neighbourhood. Uncertain edges fall back to Z.
    confident = F.avg_pool2d(masks,3,1,1,count_include_pad=False)[:,0] >= .67
    return confident & (confident.sum(0)==1)


def layers(r, pose, people, slots, colors, faces, h, w, device, cache,
           normals, mesh_id, mode, order, packed, frame):
    if mode == 'separate' and len(people)>1:
        people = separate(people,slots,order)
    def draw(group, ids):
        rgb,m,z = mesh_id(r,group,ids,colors,faces,h,w,device)
        data = dict(pose,frames=[group])
        def shade(preset,**kwargs):
            return r.render_pose_data_torch(data,0,w,h,composite='mesh_only',
                shader_preset=preset,person_brightness_falloff=1.,cache=cache,
                **kwargs).to(device=device,dtype=torch.float32)
        grey = shade('default',base_color=(.78,.78,.78))
        normal = shade('normals') if normals else None
        return rgb,m,z,grey,normal
    if mode!='mask_guard' or len(people)<2:
        return draw(people,slots)
    claim = owners(packed,frame,slots,h,w,device)
    # One winner for every channel, including the partial-order case of crossed arms.
    rgb,mask,z,grey,normal = draw(people[:1],slots[:1])
    locked = mask & claim[0]
    for i in range(1,len(slots)):
        col,m,d,g,n = draw([people[i]],[slots[i]])
        win = m & (~mask | (~locked & (claim[i] | (d<z))))
        z = torch.where(win,d,z)
        rgb = torch.where(win[...,None],col,rgb)
        grey = torch.where(win[...,None],g,grey)
        if normals:
            normal = torch.where(win[...,None],n,normal)
        locked = locked | (claim[i] & m)
        mask = mask | m
    return rgb,mask,z,grey,normal
