"""CPU-only isolated checks. Native CUDA rasterizer and browser are not exercised."""
import importlib.util
import sys
import types
import tempfile
import unittest
from pathlib import Path
import torch
from aiohttp import web

ROOT=Path(__file__).resolve().parents[1]
TEMP=tempfile.TemporaryDirectory()

def stub(name,**values):
    m=types.ModuleType(name); m.__dict__.update(values); sys.modules[name]=m; return m

stub('folder_paths',get_input_directory=lambda:TEMP.name,get_temp_directory=lambda:TEMP.name)
server=stub('server',PromptServer=types.SimpleNamespace(instance=types.SimpleNamespace(routes=web.RouteTableDef())))
# PyAV is not available in the isolated test host. Only import registration is tested.
stub('av')
comfy=stub('comfy'); comfy.__path__=[]
comfy.utils=stub('comfy.utils')
spec=importlib.util.spec_from_file_location('merged_pgs',ROOT/'__init__.py',submodule_search_locations=[str(ROOT)])
pkg=importlib.util.module_from_spec(spec); sys.modules[spec.name]=pkg; spec.loader.exec_module(pkg)
from merged_pgs.nodes import sam3d_render as R, track_body as T, fix_video_mask as M

class Progress:
    def __init__(self,n): self.n=n
    def update(self,n): pass

class FakeRaster:
    """Mock geometry: all people cover the same single pixel; closest wins."""
    @staticmethod
    def _faces_to_device(faces,device,cache): return torch.as_tensor(faces,device=device)
    @staticmethod
    def _rasterize_person(v,faces,focal,W,H,z,rgb,mask,shade):
        d=v[0,2]
        if d<z[0]:
            z[0]=d;rgb[0]=shade(torch.tensor([0]),torch.tensor([[1.,0.,0.]]))[0];mask[0]=True
    @staticmethod
    def render_pose_data_torch(pose,f,W,H,**kw):
        out=torch.zeros(H,W,3)
        if pose['frames'][0]: out[0,0]=torch.tensor([0.6,0.6,0.6])
        return out

class Tests(unittest.TestCase):
    def test_registration(self):
        self.assertEqual(set(pkg.NODE_CLASS_MAPPINGS),{'FixVedioMask-PGS','LoadVideoPGS','LoadAudioPGS','VideoInfoPGS','SAM3DBody_CustomColorRender','SAM31PGSMultiChannelRender','SAM31PGSTrackBody','SAM31PGSIDToMask','SAM31PGSTemporalStabilizer','SAM31PGSSceneReconstruction','SAM31PGSHumanSceneRender'})
        for key,cls in pkg.NODE_CLASS_MAPPINGS.items():
            self.assertTrue(callable(getattr(cls,cls.FUNCTION)))
            self.assertTrue(isinstance(cls.INPUT_TYPES(),dict))
        self.assertEqual(len(server.PromptServer.instance.routes),5)
    def test_palette(self):
        a=R.palette_for(R.PALETTE,64)
        self.assertEqual(len(set(a)),64);self.assertNotIn((0,0,0),a)
        self.assertEqual(a[:2],[(0,0,255),(255,0,0)])
        with self.assertRaises(ValueError): R.palette_for('#000000',1)
    def test_track_slots(self):
        pose={'frames':[[{},{}],[{},{}],[{},{}]]}
        packed=torch.tensor([[[1],[0]],[[0],[7]],[[1],[1]]],dtype=torch.uint8)
        p,k=R.track_slots(pose,{'packed_masks':packed})
        self.assertEqual(k,2);self.assertEqual(R.active_slots(p,1,k),[1]);self.assertEqual(R.active_slots(p,2,k),[0,1])
        with self.assertRaises(ValueError): R.track_slots({'frames':[[{}]]},{'packed_masks':packed})
    def test_chunked(self):
        imgs=torch.zeros(5,2,2,3);packed=torch.ones(5,2,1,dtype=torch.uint8);calls=[]
        def fake(**kw):
            n=len(kw['image']);calls.append(n);self.assertEqual(kw['track_data']['packed_masks'].shape[1],2)
            return ({'frames':[[{},{}] for _ in range(n)],'image_size':(2,2),'faces':[]},)
        out=T.predict_chunked(imgs,None,{'packed_masks':packed,'orig_size':(2,2)},2,predictor=fake)
        self.assertEqual(calls,[2,2,1]);self.assertEqual(len(out['frames']),5)
    def test_render(self):
        old=R._native;R._native=lambda:(FakeRaster,types.SimpleNamespace(get_torch_device=lambda:torch.device('cpu'),intermediate_device=lambda:torch.device('cpu')),types.SimpleNamespace(ProgressBar=Progress))
        def p(z):return {'pred_vertices':torch.zeros(1,3),'pred_cam_t':torch.tensor([0.,0.,float(z)])}
        pose={'frames':[[p(1),p(2)],[p(1),p(2)],[p(3),p(1)],[p(1),p(2)]],'image_size':(2,2),'faces':[[0,0,0]]}
        packed=torch.tensor([[[1],[1]],[[0],[1]],[[1],[1]],[[0],[0]]],dtype=torch.uint8)
        try:
            w,c,ids,m,d,n,j=R.render_channels(pose,track_data={'packed_masks':packed},output_geometry=True)
            self.assertEqual(w.shape,(4,2,2,3)); self.assertEqual(m.shape,(4,2,2));self.assertEqual(d.shape,w.shape)
            self.assertEqual(ids[:,0,0].tolist(),[[0.,0.,1.],[1.,0.,0.],[1.,0.,0.],[0.,0.,0.]])
            self.assertEqual(m[:,0,0].tolist(),[1.,1.,1.,0.]); self.assertTrue(torch.isfinite(d).all())
            mask,_=T.SAM31PGSIDToMask().run(ids,j,'1');self.assertEqual(mask[:,0,0].tolist(),[0.,1.,1.,0.])
            result=R.render_channels(pose,track_data={'packed_masks':packed},output_geometry=False)
            self.assertIsNone(result[4]);self.assertIsNone(result[5])
            with self.assertRaises(ValueError):R.render_channels(pose)
        finally:R._native=old
    def test_mask_editor_empty(self):
        r=M.FixVedioMaskPGSNode().execute()
        self.assertEqual(r['result'][0][0].shape,(1,64,64,3))
    def test_blur_small(self):
        r=M.FixVedioMaskPGSNode()._apply_blur(torch.ones(1,2,2,3),5)
        self.assertEqual(r.shape,(1,2,2,3));self.assertTrue(torch.allclose(r,torch.ones_like(r)))
    def test_probe_path(self):
        from merged_pgs.nodes.lib.video_io import resolve_video_path
        with self.assertRaises(ValueError):resolve_video_path({'videoFile':'/etc/passwd'})
        p=Path(TEMP.name)/'demo.mp4';p.touch()
        self.assertEqual(resolve_video_path({'videoFile':p.name}),str(p))

if __name__=='__main__': unittest.main(verbosity=2)
