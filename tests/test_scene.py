"""CPU tests for fixed-camera depth fusion and joint compositor.
Native model calls and rasterizer are mocked; no GPU or real MoGe checkpoint.
"""
import json, types, unittest
import torch
from test_plugin import R, FakeRaster, Progress
from merged_pgs.nodes import scene_reconstruction as S

class SceneTests(unittest.TestCase):
    def test_indices(self):
        self.assertEqual(S.sample_indices(1,12,16),[0]);self.assertEqual(S.sample_indices(30,12,16),[0,12,24,29]);i=S.sample_indices(100,1,8);self.assertEqual((i[0],i[-1],len(i)),(0,99,8))
    def test_fusion_scale_and_exclusion(self):
        d=torch.full((16,16),4.); a=torch.ones_like(d,dtype=torch.bool);b=a.clone();a[2:4,2:4]=False;b[6:9,6:9]=False
        bad=d*2;bad[6:8,6:8]=.1
        z,m,sc,ac,_,_=S.fuse_depth([d,bad],[a,b]);self.assertTrue(m.all());torch.testing.assert_close(z,d);self.assertEqual(sc,[1.,.5]);self.assertEqual(ac,[0,1])
    def test_unknown_background(self):
        d=torch.ones(16,16);m=torch.ones_like(d,dtype=torch.bool);m[:2]=False
        z,v,*_=S.fuse_depth([d,d],[m,m]);self.assertTrue(torch.isinf(z[:2]).all());self.assertFalse(v[:2].any())
    def test_reject_inconsistent_depth(self):
        d=torch.ones(16,16);m=torch.ones_like(d,dtype=torch.bool);d2=d.clone();d2[:8]*=4;d2[8:]*=.25
        _,_,sc,ac,*_=S.fuse_depth([d,d2],[m,m],.1);self.assertEqual(ac,[0]);self.assertIsNone(sc[1])
    def test_mask_dilation(self):
        m=torch.zeros(9,9,dtype=torch.bool);m[4,4]=True;self.assertEqual(int(S.dilate(m,1).sum()),9)
    def test_mesh_and_normals(self):
        z=torch.ones(8,8)*3;m=torch.ones_like(z,dtype=torch.bool);p=S.points_from_depth(z,m,1.);n=S.scene_normals(p,m);torch.testing.assert_close(n[...,2],-torch.ones_like(z));v,f,uv=S.mesh_arrays(p,m,1,.05);self.assertEqual(len(f),98);self.assertTrue((v[:,2]==-3).all());self.assertEqual(len(uv),len(v))
        # Face outward toward camera after glTF conversion.
        t=v[f[0]];self.assertGreater(float(torch.cross(t[1]-t[0],t[2]-t[0],dim=0)[2]),0)
    def test_mesh_depth_edges(self):
        z=torch.ones(8,8);z[:,4:]=4;m=torch.ones_like(z,dtype=torch.bool);p=S.points_from_depth(z,m,1.);v,f,_=S.mesh_arrays(p,m,1,.06);self.assertTrue(((v[f][:,:,2].amax(1)-v[f][:,:,2].amin(1))==0).all())
    def test_compose(self):
        bz=torch.tensor([[1.,3.,2.,1.]]) ; sz=torch.tensor([[2.,2.,float('inf'),2.]])
        bm=torch.tensor([[True,True,True,False]]);sv=torch.tensor([[True,True,False,True]])
        vis,z,valid=S.compose_visibility(bm,bz,sz,sv,1.,0.);self.assertEqual(vis.tolist(),[[True,False,True,False]]);self.assertEqual(z.tolist(),[[1.,2.,2.,2.]]);self.assertTrue(valid.all())
    def test_scale_and_bias(self):
        bm=torch.ones(1,1,dtype=torch.bool);z=torch.tensor([[2.]])
        self.assertFalse(S.compose_visibility(bm,z,z,bm,2.,0.)[0].item());self.assertTrue(S.compose_visibility(bm,z,z,bm,1.01,.03)[0].item())
    def test_reconstruct_mock(self):
        imgs=torch.zeros(3,16,16,3);packed=torch.zeros(3,1,16,16,dtype=torch.uint8);packed[0,0,3:6,3:6]=1;packed[1:,0,6:9,6:9]=1; calls=[]
        def infer(model,img,level,fov,refine):
            calls.append(fov);K=torch.tensor([[[1.,0,.5],[0,1.,.5],[0,0,1.]]]);return {'depth':torch.ones(1,16,16)*4,'intrinsics':K,'mask':torch.ones(1,16,16,dtype=torch.bool)}
        scene,im,mesh,fov,rep=S.reconstruct(imgs,{'packed_masks':packed,'orig_size':(16,16)},None,scene_long_side=16,keyframe_interval=1,mask_expand=0,infer=infer,unpack=lambda x:x.bool(),motion_check=lambda *a:0.)
        self.assertEqual(len(calls),3);self.assertEqual(calls[0],0.);self.assertGreater(calls[1],0.);self.assertAlmostEqual(fov,53.1301,places=3);self.assertTrue(scene['valid'].all());self.assertEqual(len(scene['calibration']),3);self.assertEqual(im.shape,(1,16,16,3));self.assertEqual(json.loads(rep)['background_coverage'],1.0);self.assertGreater(len(mesh[1]),0)
        with self.assertRaisesRegex(ValueError,'camera motion'):S.reconstruct(imgs,{'packed_masks':packed},None,scene_long_side=16,keyframe_interval=1,infer=infer,unpack=lambda x:x.bool(),motion_check=lambda *a:.1)
    def test_track_mismatch(self):
        with self.assertRaises(ValueError):S.validate_track({'packed_masks':torch.ones(2,1,1)},3,(16,16))
    def test_camera_focal_mismatch(self):
        with self.assertRaisesRegex(ValueError,'camera differ'):S.frame_people({'frames':[[{'focal_length':20.}]]},torch.ones(1,1,1),None,0,10.,10.)
    def test_joint_render_mock(self):
        h=w=8;z=torch.full((h,w),2.);m=torch.ones(h,w,dtype=torch.bool);p=S.points_from_depth(z,m,1.);n=S.scene_normals(p,m)
        scene={'depth':z,'valid':m,'normal':n,'gray':S.shade_scene(n,m,.72),'focal_norm_y':1.,'n_frames':2,'image_size':(h,w),'report':{'background_coverage':1.},'calibration':[]}
        def body(d):return {'pred_vertices':torch.zeros(1,3),'pred_cam_t':torch.tensor([0.,0.,d]),'focal_length':8.}
        pose={'frames':[[body(1.)],[body(3.)]],'image_size':(h,w),'faces':[[0,0,0]]};track={'packed_masks':torch.ones(2,1,1,dtype=torch.uint8),'orig_size':(h,w)}
        old=R._native;R._native=lambda:(FakeRaster,types.SimpleNamespace(get_torch_device=lambda:torch.device('cpu'),intermediate_device=lambda:torch.device('cpu')),types.SimpleNamespace(ProgressBar=Progress))
        try:
            white,color,ids,mask,depth,normal,mapping,report=S.render_joint(pose,track,scene,scale_mode='manual',manual_body_scale=1.,output_geometry=True,render_long_side=8)
            self.assertEqual(ids[:,0,0].tolist(),[[0.,0.,1.],[0.,0.,0.]]);self.assertEqual(mask[:,0,0].tolist(),[1.,0.]);self.assertEqual(white.shape,(2,8,8,3));self.assertTrue(torch.isfinite(depth).all());self.assertTrue(torch.isfinite(normal).all());torch.testing.assert_close(white[1],scene['gray']);self.assertEqual(json.loads(report)['body_to_scene_scale'],1.)
            with self.assertRaisesRegex(ValueError,'insufficient'):S.render_joint(pose,track,scene,scale_mode='auto',render_long_side=8)
        finally:R._native=old
    def test_calibration_mock(self):
        class FullRaster(FakeRaster):
            @staticmethod
            def _rasterize_person(v,faces,focal,W,H,z,rgb,mask,shade):
                z.fill_(v[0,2]);mask.fill_(True);rgb[:]=shade(torch.tensor([0]),None)[0]
        scene={'depth':torch.full((8,8),4.),'focal_norm_y':1.,'calibration':[(0,torch.full((8,8),4.))]}
        p={'pred_vertices':torch.zeros(1,3),'pred_cam_t':torch.tensor([0.,0.,2.]),'focal_length':8.};pose={'frames':[[p]],'image_size':(8,8)}
        scale,n,pix=S.estimate_scale(scene,pose,torch.ones(1,1,1),None,torch.tensor([[0.,0.,1.]]),FullRaster,torch.tensor([[0,0,0]]),torch.device('cpu'))
        self.assertAlmostEqual(scale,2.);self.assertEqual((n,pix),(1,64))
    def test_depth_range_stable(self):
        z=torch.tensor([[2.,float('inf')]]);v=torch.tensor([[True,False]]);d=S.depth_visual(z,v,1.,10.);self.assertTrue(torch.isfinite(d).all());self.assertEqual(d[0,1,0],0.)

if __name__=='__main__':unittest.main(verbosity=2)
