"""CPU synthetic checks; native MHR forward and rasterizer are mocked."""
import sys, types, unittest
import numpy as np
import torch
from test_plugin import pkg, R, FakeRaster, Progress, stub
from merged_pgs.nodes import temporal_stabilizer as S


def person(x=0,z=2,shape=0,scale=0,angle=0,focal=100):
    return {'global_rot':np.array([angle,0,0],np.float32), 'body_pose_params':np.zeros(130,np.float32),
            'hand_pose_params':np.zeros(12,np.float32),'shape_params':np.full(5,shape,np.float32),
            'scale_params':np.full(3,scale,np.float32),'expr_params':np.zeros(6,np.float32),
            'pred_cam_t':np.array([x,0,z],np.float32),'focal_length':np.array(focal,np.float32),
            'pred_vertices':np.zeros((3,3),np.float32),'pred_pose_raw':np.zeros(8,np.float32),
            'mask':torch.ones(2,2,1),'bbox':np.array([0,0,2,2],np.float32)}


def clip(frames,mask):
    return {'frames':frames,'image_size':(2,2),'faces':[[0,1,2]]}, {'packed_masks':torch.tensor(mask,dtype=torch.uint8)[...,None],'orig_size':(2,2)}


class TemporalTests(unittest.TestCase):
    def test_lock_per_id_and_shared_focal(self):
        p,t=clip([[person(shape=i,scale=i,focal=100+i),person(shape=20+i,scale=30+i,focal=200+i)] for i in range(5)],[[1,1]]*5)
        out,r=S.stabilize_params(p,t)
        for f in out['frames']:
            np.testing.assert_allclose(f[0]['shape_params'],2);np.testing.assert_allclose(f[1]['shape_params'],22)
            np.testing.assert_allclose(f[0]['scale_params'],2);np.testing.assert_allclose(f[1]['scale_params'],32)
            self.assertEqual(float(f[0]['focal_length']),152);self.assertEqual(float(f[1]['focal_length']),152)
        np.testing.assert_allclose(p['frames'][0][0]['shape_params'],0)
        self.assertEqual(r['visible_slots'],10)
    def test_gap_same_id_only_and_no_tracker_mutation(self):
        p,t=clip([[person(x=i*.02),person(x=1)] for i in range(5)],[[1,1],[0,1],[0,1],[1,1],[1,1]])
        before=t['packed_masks'].clone();out,r=S.stabilize_params(p,t,pose_strength=0,camera_strength=0)
        self.assertEqual(r['repaired_gap_slots'],2);self.assertTrue(out[S.ACTIVE].all())
        self.assertAlmostEqual(float(out['frames'][1][0]['pred_cam_t'][0]),.02,places=6)
        self.assertIsNone(out['frames'][1][0]['mask']);self.assertTrue(torch.equal(t['packed_masks'],before))
    def test_large_jump_and_long_gap_not_filled(self):
        p,t=clip([[person(x=x)] for x in [0,0,0,3,3,3,3,3,3]],[[1],[0],[0],[1],[0],[0],[0],[0],[1]])
        out,r=S.stabilize_params(p,t,max_missing_frames=3)
        self.assertEqual(r['repaired_gap_slots'],0)
    def test_cut_protects_gaps_and_shape(self):
        p,t=clip([[person(shape=x)] for x in [0,0,0,10,10,10]],[[1],[1],[0],[0],[1],[1]])
        images=torch.cat((torch.zeros(3,2,2,3),torch.ones(3,2,2,3)))
        out,r=S.stabilize_params(p,t,images=images)
        self.assertEqual(r['cut_frames'],[3]);self.assertEqual(r['repaired_gap_slots'],0)
        np.testing.assert_allclose(out['frames'][0][0]['shape_params'],0);np.testing.assert_allclose(out['frames'][5][0]['shape_params'],10)
    def test_tail_only_when_source_available(self):
        p,t=clip([[person()] for _ in range(5)],[[1],[1],[1],[1],[0]])
        out,r=S.stabilize_params(p,t);self.assertEqual(r['repaired_tail_slots'],0)
        out,r=S.stabilize_params(p,t,images=torch.zeros(5,2,2,3));self.assertEqual(r['repaired_tail_slots'],1)
        self.assertTrue(out[S.ACTIVE][-1,0])
        out,r=S.stabilize_params(p,t,images=torch.zeros(5,2,2,3),repair_tail_frames=0);self.assertFalse(out[S.ACTIVE][-1,0])
        out,r=S.stabilize_params(p,t,images=torch.cat((torch.zeros(4,2,2,3),torch.ones(1,2,2,3))));self.assertFalse(out[S.ACTIVE][-1,0])
    def test_camera_and_rotation_spike_repair(self):
        p,t=clip([[person(z=5,angle=2) if i==2 else person()] for i in range(5)],[[1]]*5)
        out,r=S.stabilize_params(p,t,pose_strength=0,camera_strength=0)
        self.assertEqual(r['repaired_spike_slots'],1)
        np.testing.assert_allclose(out['frames'][2][0]['pred_cam_t'],[0,0,2]);np.testing.assert_allclose(out['frames'][2][0]['global_rot'],0)
    def test_angle_wrap_and_fast_rotation(self):
        arr=np.array([[3.1,0,0],[-3.1,0,0],[3.1,0,0]],np.float32)
        out=S.smooth_array(arr,7,1,angular=3)
        self.assertTrue(np.abs(out[:,0]).min()>3)
        p,t=clip([[person(angle=i*.7)] for i in range(6)],[[1]]*6)
        out,r=S.stabilize_params(p,t,pose_strength=1,rotation_threshold=30)
        np.testing.assert_allclose([f[0]['global_rot'][0] for f in out['frames']],np.arange(6)*.7,atol=1e-6)
    def test_invalid_pose_treated_as_missing(self):
        p,t=clip([[person()] for _ in range(5)],[[1]]*5);p['frames'][2][0]['pred_cam_t'][2]=np.nan
        out,r=S.stabilize_params(p,t)
        self.assertEqual(r['invalid_slots'],1);self.assertEqual(r['repaired_gap_slots'],1)
        self.assertTrue(np.isfinite(out['frames'][2][0]['pred_cam_t']).all())
    def test_rebuild_mesh_and_chunk_batch(self):
        p,t=clip([[person()] for _ in range(5)],[[1],[1],[1],[1],[0]])
        out,r=S.stabilize_params(p,t)
        calls=[]
        class FakeHead:
            def mhr_forward(self,**kw):
                b=len(kw['global_rot']);calls.append(b)
                return torch.ones(b,3,3),torch.ones(b,308,3),torch.ones(b,2,3),torch.ones(b,6),torch.eye(3).expand(b,2,3,3).clone()
        stub('comfy.model_management',load_model_gpu=lambda x:None,get_torch_device=lambda:torch.device('cpu'))
        sys.modules['comfy.utils'].ProgressBar=Progress
        body=types.SimpleNamespace(model=types.SimpleNamespace(head_pose=FakeHead()))
        S.rebuild_mesh(out,body,batch_size=3);self.assertEqual(calls,[3,1])
        np.testing.assert_allclose(out['frames'][0][0]['pred_vertices'][0],[1,-1,-1]);self.assertEqual(out['frames'][0][0]['pred_keypoints_2d'].shape,(70,2))
        self.assertNotIn('pred_pose_raw',out['frames'][0][0]);self.assertIn('pred_pose_raw',p['frames'][0][0])
    def test_renderer_consumes_visibility_and_preserves_colors(self):
        p,t=clip([[person(z=1),person(z=2)] for _ in range(3)],[[1,1],[0,1],[1,1]])
        out,r=S.stabilize_params(p,t,pose_strength=0,camera_strength=0)
        old=R._native;R._native=lambda:(FakeRaster,types.SimpleNamespace(get_torch_device=lambda:torch.device('cpu'),intermediate_device=lambda:torch.device('cpu')),types.SimpleNamespace(ProgressBar=Progress))
        try:
            res=R.render_channels(out,track_data=t)
            self.assertEqual(res[2][:,0,0].tolist(),[[0.,0.,1.]]*3)
            with self.assertRaises(ValueError):R.render_channels(out,track_data={'packed_masks':torch.ones_like(t['packed_masks'])})
        finally:R._native=old
    def test_manual_cut_and_odd_windows(self):
        self.assertEqual(S.shot_ranges(10,cut_frames='3,7'),[(0,3),(3,7),(7,10)])
        p,t=clip([[person()]],[[1]])
        with self.assertRaises(ValueError):S.stabilize_params(p,t,pose_window=4)

if __name__=='__main__':unittest.main(verbosity=2)
