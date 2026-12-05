"""Reuse core tracking once, then run core SAM3D prediction in frame chunks."""
import logging
import torch
log = logging.getLogger('SAM31PGS')


def predict_chunked(images, body_model, track_data, chunk_frames=32, batch_size=32,
                    run_hand_refinement=True, fov=0.0, predictor=None):
    if predictor is None:
        from comfy_extras.nodes_sam3d_body import SAM3DBody_Predict
        predictor = SAM3DBody_Predict.execute
    n = len(images)
    packed = track_data.get('packed_masks')
    if not n or packed is None or packed.shape[1] == 0:
        raise ValueError('SAM3 found no tracked objects; check prompt/initial masks')
    if packed.shape[0] != n or tuple(track_data.get('orig_size', images.shape[1:3])) != tuple(images.shape[1:3]):
        raise ValueError('Track data must match the input video frame count and resolution')
    chunk_frames = max(1, int(chunk_frames))
    combined = None
    for start in range(0,n,chunk_frames):
        end=min(start+chunk_frames,n)
        # Slice only the frame axis, preserving global object slots.
        sub=dict(track_data,packed_masks=packed[start:end],n_frames=end-start)
        result=predictor(sam3d_body_model=body_model,image=images[start:end],track_data=sub,
                         run_hand_refinement=run_hand_refinement,fov=fov,batch_size=batch_size)[0]
        if len(result['frames']) != end-start or any(len(f)!=packed.shape[1] for f in result['frames']):
            raise RuntimeError('Native SAM3D prediction changed the expected tracking slot order/count')
        if combined is None:
            combined=dict(result,frames=[])
        combined['frames'].extend(result['frames'])
        log.info('SAM31PGS: Body prediction %d/%d frames',end,n)
    return combined


class SAM31PGSTrackBody:
    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{
            'images':('IMAGE',), 'sam3d_body_model':('SAM3D_BODY_MODEL',),
            'detection_threshold':('FLOAT',{'default':0.5,'min':0.0,'max':1.0,'step':0.01}),
            'max_objects':('INT',{'default':4,'min':1,'max':64}),
            'detect_interval':('INT',{'default':1,'min':1,'max':120}),
            'chunk_frames':('INT',{'default':32,'min':1,'max':512}),
            'batch_size':('INT',{'default':32,'min':1,'max':512}),
            'run_hand_refinement':('BOOLEAN',{'default':True}),
            'fov':('FLOAT',{'default':0.0,'min':0.0,'max':179.0,'step':0.1}),
        },'optional':{
            'sam3_model':('MODEL',), 'conditioning':('CONDITIONING',),
            'initial_mask':('MASK',), 'track_data':('SAM3_TRACK_DATA',),
        }}
    RETURN_TYPES=('MHR_POSE_DATA','SAM3_TRACK_DATA')
    RETURN_NAMES=('pose_data','track_data')
    FUNCTION='run'
    CATEGORY='PGS/SAM3.1'
    DESCRIPTION='Track the complete clip once (or reuse existing SAM3_TRACK_DATA), then chunk native SAM3D Body inference without changing global tracking slots. Model loaders and text conditioning are native ComfyUI nodes.'
    def run(self,images,sam3d_body_model,detection_threshold=0.5,max_objects=4,detect_interval=1,
            chunk_frames=32,batch_size=32,run_hand_refinement=True,fov=0.0,
            sam3_model=None,conditioning=None,initial_mask=None,track_data=None):
        if track_data is None:
            if sam3_model is None or (conditioning is None and initial_mask is None):
                raise ValueError('Connect SAM3 model + text conditioning or initial_mask, or reuse track_data')
            from comfy_extras.nodes_sam3 import SAM3_VideoTrack
            track_data=SAM3_VideoTrack.execute(images=images,model=sam3_model,conditioning=conditioning,
                initial_mask=initial_mask,detection_threshold=detection_threshold,max_objects=max_objects,
                detect_interval=detect_interval)[0]
        pose=predict_chunked(images,sam3d_body_model,track_data,chunk_frames,batch_size,run_hand_refinement,fov)
        return pose,track_data


class SAM31PGSIDToMask:
    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{'id_map':('IMAGE',),'id_mapping_json':('STRING',{'forceInput':True}),'object_indices':('STRING',{'default':'0'}), 'tolerance':('FLOAT',{'default':0.002,'min':0.0,'max':0.1,'step':0.001})}}
    RETURN_TYPES=('MASK','IMAGE')
    RETURN_NAMES=('mask','mask_image')
    FUNCTION='run'
    CATEGORY='PGS/SAM3.1'
    def run(self,id_map,id_mapping_json,object_indices='0',tolerance=0.002):
        import json
        objects=json.loads(id_mapping_json)['objects']
        indices={int(i.strip()) for i in object_indices.split(',') if i.strip()}
        if not indices: indices={o['index'] for o in objects}
        known={o['index'] for o in objects}
        if indices-known: raise ValueError(f'Unknown object indices: {sorted(indices-known)}')
        mask=torch.zeros(id_map.shape[:-1],device=id_map.device,dtype=torch.bool)
        for obj in objects:
            if obj['index'] not in indices: continue
            h=obj['color'].lstrip('#')
            rgb=torch.tensor([int(h[i:i+2],16)/255 for i in (0,2,4)],device=id_map.device,dtype=id_map.dtype)
            mask |= (id_map-rgb).abs().amax(dim=-1)<=tolerance
        mask=mask.float()
        return mask,mask[...,None].expand(-1,-1,-1,3)

NODE_CLASS_MAPPINGS={'SAM31PGSTrackBody':SAM31PGSTrackBody,'SAM31PGSIDToMask':SAM31PGSIDToMask}
NODE_DISPLAY_NAME_MAPPINGS={'SAM31PGSTrackBody':'SAM3.1 Track + 3D Body Chunked Predict (PGS)','SAM31PGSIDToMask':'SAM3.1 ID Channel to Person Mask (PGS)'}
