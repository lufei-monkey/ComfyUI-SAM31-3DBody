import unittest
from unittest.mock import patch
import torch
from test_plugin import R
from merged_pgs.nodes import overlap as O

def body(z):
    return dict(pred_cam_t=torch.tensor([.1,0.,z]),focal_length=200.,
                pred_vertices=torch.tensor([[-.5,-.3,-.4],[.5,0,.4],[0,.2,.15]]))
def xyz(p):
    return p['pred_cam_t']+p['pred_vertices']

class OverlapTests(unittest.TestCase):
    def test_slab_and_projection(self):
        group=[body(2.),body(2.1),body(2.2)]
        out=O.separate(group,[0,1,2],[1,2,0])
        for i,j in [(1,2),(2,0)]:
            self.assertLess(xyz(out[i])[:,2].max(),xyz(out[j])[:,2].min())
        for old,new in zip(group,out):
            a,b=xyz(old),xyz(new)
            torch.testing.assert_close(a[:,:2]/a[:,2:],b[:,:2]/b[:,2:])
        self.assertEqual(group[0]['pred_cam_t'][2],2.)
    def test_unrelated(self):
        p,q=body(3.),body(3.)
        q['pred_cam_t'][0]=10.
        self.assertIs(O.separate([p,q],[0,1],[0,1])[0],p)
    def test_order(self):
        f=[[body(1.),body(2.)],[body(3.),body(2.)],[body(1.),body(2.)]]
        self.assertEqual(O.order_for(f,None,None,''),[0,1])
        self.assertEqual(O.order_for(f,None,None,'1'),[1,0])
        with self.assertRaises(ValueError): O.order_for(f,None,None,'0,0')
    def test_mask_conflict(self):
        masks=torch.ones(1,2,6,6)
        masks[0,1,:,:3]=0
        o=O.owners(masks,0,[0,1],6,6,'cpu',lambda v:v)
        self.assertTrue(o[0,2,0]);self.assertFalse(o[:,2,5].any())
    def test_crossed_channels(self):
        class Render:
            @staticmethod
            def render_pose_data_torch(p,f,w,h,shader_preset,**kw):
                return torch.full((h,w,3),p['frames'][0][0]['value']+(10 if shader_preset=='normals' else 0))
        def mesh(r,group,ids,colors,faces,h,w,device):
            v=group[0]['value']
            return torch.full((h,w,3),v),torch.ones(h,w,dtype=torch.bool),torch.full((h,w),v)
        claim=torch.tensor([[[1,0,0]],[[0,1,0]]],dtype=torch.bool)
        with patch.object(O,'owners',return_value=claim):
            col,m,z,g,n=O.layers(Render,{},[dict(value=1.),dict(value=2.)],[0,1],None,None,1,3,'cpu',{},True,mesh,'mask_guard',[],None,0)
        self.assertEqual(z.tolist(),[[1,2,1]])
        for t in [g,col,n-10]: torch.testing.assert_close(t[:,:,0],z)
        self.assertTrue(m.all())
