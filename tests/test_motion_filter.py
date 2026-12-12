import unittest
import numpy as np
from test_temporal import S, clip, person


class MotionFilterTests(unittest.TestCase):
    def test_banded_matches_dense(self):
        rng = np.random.default_rng(7)
        for n in (3, 4, 31):
            x = rng.normal(size=(n, 6))
            w = rng.uniform(.025, 1, size=x.shape)
            D = np.diff(np.eye(n), 2, axis=0)
            expected = np.stack([np.linalg.solve(np.diag(b)+21*D.T@D,b*a)
                                 for a,b in zip(x.T,w.T)],axis=1)
            np.testing.assert_allclose(S._trajectory_fit(x,w,21.), expected, atol=1e-9)

    def test_constant_motion_endpoints_and_wrap(self):
        x = np.linspace(2.8, 4.4, 33)[:,None]
        y = S.stable_trajectory((x+np.pi)%(2*np.pi)-np.pi, 11, .95, 1)
        np.testing.assert_allclose(x, y, atol=1e-6)
        np.testing.assert_array_equal(S.stable_trajectory(x,11,0),x.astype('f'))

    def test_turn_does_not_disable_hand_filter(self):
        frames = []
        for i in range(30):
            p = person(angle=.7*i)
            p['hand_pose_params'][0] = .1*(-1)**i
            p['body_pose_params'][4] = .9 if i==15 else 0
            frames.append([p])
        args = clip(frames,[[1]]*30)
        out,_ = S.stabilize_params(*args,pose_window=11,pose_strength=.95)
        self.assertLess(np.std([f[0]['hand_pose_params'][0] for f in out['frames']]),.04)
        self.assertLess(abs(out['frames'][15][0]['body_pose_params'][4]),.04)
        self.assertAlmostEqual(frames[15][0]['body_pose_params'][4],.9,places=5)

    def test_projected_path_and_cut(self):
        z = np.exp(np.linspace(0,1,25))
        x = np.arange(25)*.01
        cam = np.stack([x*z,-x*z,z],axis=1)
        y = S.stable_trajectory(cam,13,.95,camera=True)
        np.testing.assert_allclose(y,cam,atol=1e-6)
        poses = [[person(x=float(i>=8))] for i in range(16)]
        out,_ = S.stabilize_params(*clip(poses,[[1]]*16),cut_frames='8')
        np.testing.assert_allclose([p[0]['pred_cam_t'][0] for p in out['frames']],np.arange(16)>=8,atol=1e-7)

    def test_legacy_and_slot_isolation(self):
        frames = [[person(x=.03*(-1)**i),person(x=1)] for i in range(25)]
        args = clip(frames,[[1,1]]*25)
        old,_ = S.stabilize_params(*args,motion_filter='legacy')
        new,_ = S.stabilize_params(*args)
        np.testing.assert_allclose([f[1]['pred_cam_t'][0] for f in new['frames']],1,atol=1e-6)
        for data in (old,new):
            self.assertEqual(len(data['frames']),25)
        self.assertLess(np.std([f[0]['pred_cam_t'][0] for f in new['frames'][4:-4]]),
                        np.std([f[0]['pred_cam_t'][0] for f in old['frames'][4:-4]]))
