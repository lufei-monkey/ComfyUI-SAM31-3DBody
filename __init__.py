"""Unified V1 registration; the original workflow IDs remain unchanged."""
from .nodes import fix_video_mask, load_ref, sam3d_render, track_body, temporal_stabilizer, scene_reconstruction

NODE_CLASS_MAPPINGS = {
    **fix_video_mask.NODE_CLASS_MAPPINGS,
    **load_ref.NODE_CLASS_MAPPINGS,
    **sam3d_render.NODE_CLASS_MAPPINGS,
    **track_body.NODE_CLASS_MAPPINGS,
    **temporal_stabilizer.NODE_CLASS_MAPPINGS,
    **scene_reconstruction.NODE_CLASS_MAPPINGS,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    **fix_video_mask.NODE_DISPLAY_NAME_MAPPINGS,
    **load_ref.NODE_DISPLAY_NAME_MAPPINGS,
    **sam3d_render.NODE_DISPLAY_NAME_MAPPINGS,
    **track_body.NODE_DISPLAY_NAME_MAPPINGS,
    **temporal_stabilizer.NODE_DISPLAY_NAME_MAPPINGS,
    **scene_reconstruction.NODE_DISPLAY_NAME_MAPPINGS,
}
WEB_DIRECTORY = "./web"
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]
