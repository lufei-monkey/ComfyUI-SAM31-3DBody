# ComfyUI-SAM31-3DBody-PGS v1.1.0

合并自用户提供的 `sam3.1.zip`：Custom Color Render、FixVedioMask-PGS、LoadRef-PGS。目标运行环境为 ComfyUI 0.45.0（原生 SAM3/SAM3.1、SAM3D Body）。不修改核心代码。保留原始节点 ID、HTTP 路由与前端功能；新功能单独注册，以降低旧工作流迁移风险。

## 安装

1. 关闭 ComfyUI。备份旧插件，将原先安装的三个独立插件移出 `custom_nodes`（如仍在其中会重复注册节点和 HTTP 路由）。不要删除模型或 ComfyUI 原生 SAM 节点。请勿同时安装旧版本与本合并版。
2. 将本 ZIP 解压到 `ComfyUI/custom_nodes/`，确认目录结构为 `custom_nodes/ComfyUI-SAM31-3DBody/__init__.py`。
3. 使用 ComfyUI 自身 Python 环境：

```bash
cd /app/ComfyUI/custom_nodes/ComfyUI-SAM31-3DBody
python -m pip install -r requirements.txt
python -c 'import cv2; print(cv2.__version__)'
python -m compileall -q .
```

仅在缺少 cv2 时安装 `opencv-python-headless`；已有 opencv-python / opencv-contrib-python 不要重复安装。使用 ffprobe/ffmpeg 的功能建议系统安装 FFmpeg。重启 ComfyUI 并强制刷新网页。保留旧版备份以便回滚。

## 节点清单（9 个）

| 节点 ID | 显示名 | 说明 |
|---|---|---|
| LoadVideoPGS | Load Video (PGS) | 原视频裁剪、帧率、分段、音频读取 |
| LoadAudioPGS | Load Audio (PGS) | 原音频读取与裁剪 |
| VideoInfoPGS | Video Info (PGS) | 视频元信息 |
| FixVedioMask-PGS | FixVedioMask-PGS | 时间轴、画笔、遮罩混合修复 |
| SAM3DBody_CustomColorRender | Render SAM3D Body (Custom Color ID) | 原单 IMAGE 接口，原人物列表着色逻辑，兼容旧流程 |
| SAM31PGSTrackBody | SAM3.1 Track + 3D Body Chunked Predict (PGS) | 整段追踪或复用追踪结果，再分批人体推理 |
| SAM31PGSMultiChannelRender | SAM3.1 + 3D Body Multi-Channel Render (PGS) | 独立白模、彩模、ID、MASK、可选深度及法线 |
| SAM31PGSIDToMask | SAM3.1 ID Channel to Person Mask (PGS) | 按 ID 选择人物遮罩 |
| SAM31PGSTemporalStabilizer | SAM3D Body Temporal Stabilizer (PGS) | 同 ID 的时序稳定、体型锁定、短缺帧修复、原生 MHR 网格重建 |

## 推荐连接方式

### A. 整段追踪 + 分块推理

- `Load Video (PGS).frames` → 新 `SAM3.1 Track + 3D Body Chunked Predict (PGS).images`。
- 使用原生 SAM3.1 模型加载节点，将 MODEL 接入 `sam3_model`。使用原生 SAM3 对应文本编码节点生成 person CONDITIONING，或传入首帧 `initial_mask`。也可跳过追踪，直接连接已有的 `SAM3_TRACK_DATA` 到 `track_data`（优先使用）。
- `Load SAM3D Body Model` → `sam3d_body_model`。
- `pose_data` 可直接接多通道节点，或先接 `SAM3D Body Temporal Stabilizer (PGS)`。不建议同时叠加原生 Smooth；如需原生表情节点，放在稳定器之前，并保持帧与对象槽位顺序。
- 同一个 `track_data` 接多通道节点 `track_data`。**不要针对每个 H3 分段重新运行 SAM3 追踪。**
- 若需 FOV，可连接上游 MoGe 对应几何估计 + FOV 节点（将 fov widget 转输入）。RT-DETR 仍可在原生检测流程中使用，不是本节点必要依赖。

### B. 直接使用已有原生流程

`Run SAM3 Video Track` → `Run SAM3D Body Prediction` → 新多通道渲染。把同一个 SAM3 `track_data` 同时连接渲染节点。此方案亦可使用既有的 MoGe / RT-DETR / 动作平滑节点。旧白模节点仍可单独使用，但旧节点仍按人物列表索引着色，不提供独立 ID。

### 多通道输出

| 接口 | 类型 | 含义 |
|---|---|---|
| white_model | IMAGE | 黑底中性灰白光影 Mesh |
| color_model | IMAGE | ID 颜色与灰白光影混合，可选背景 |
| id_map | IMAGE | 黑底纯色 Mesh ID 通道，不含光影；逐像素深度遮挡 |
| person_mask | MASK | 全部可见人体的二值 Mesh 剪影 |
| depth | IMAGE | 可选，每帧独立归一化近白远黑深度（非全局米制深度） |
| normal | IMAGE | 可选，视空间法线 RGB |
| id_mapping_json | STRING | 对象槽位与 RGB 十六进制映射 |

`output_geometry=false`（默认）时 depth/normal 返回 None，请勿连接消费这两个输出的节点；需要时打开。`background` 只影响彩色输出，不污染 ID/白模。原视频音频使用 `Load Video (PGS).audio` 原接口；不是渲染节点新生成的音频。

独立 `id_map` 与 `id_mapping_json` 接入 `ID Channel to Person Mask`，`object_indices` 填 `0`、`1` 或 `0,2`，空字符串选择全部。ID 通道建议存为 PNG 序列或无损 RGB，不要经过 H.264、双线性缩放、模糊、色阶，否则纯色可能偏移。若在 FixVedioMask-PGS 中编辑 ID，关闭模糊、灰度及非正常混合。

## 初测设置（不是 H200 基准）

- 24 FPS，先测试 48–124 帧；长边 768 或 1024。
- detection_threshold=0.5，max_objects=实际人数，detect_interval=1。
- chunk_frames=32，batch_size=32；显存紧张时降为 8/16。
- tint_strength=0.5，strict_ids=true，output_device=cpu。
- 先关闭 output_geometry；确实需要深度/法线时再开启。

## 优化及边界

- 统一 V1 注册，前端两个模块分别保留目录，修正相对脚本引用；保持节点 ID 与 HTTP 路由。
- 修复遮罩节点不连接输入时未初始化的预览变量、极小图反射 padding、混合时设备不一致、预览 BF16 转 NumPy，以及视频探测路径越界。
- 追踪使用原生 SAM3 全片结果；人体推理只切帧轴，不重新分配对象槽位，按批降低原生 mask 解包的峰值。原生模型可能仍按不可见对象槽位推理，渲染时跳过空 mask 槽位。长遮挡、新 ID 或追踪误识别仍可能导致人物变化，不能保证跨独立追踪任务同一身份。
- 新渲染节点使用原生 v0.45.0 rasterizer 的逐像素 Z-buffer，依赖其私有 `_rasterize_person` 和 `_faces_to_device` API。其他版本需要验证。新版不带追踪数据时，多人 strict_ids 会报错而不是假装稳定；关闭后只是列表索引预览。
- 面部表情、骨骼平滑、MoGe、RT-DETR 继续使用 ComfyUI 原生节点，不在本包重新实现。模型文件不包含在 ZIP。
- 输出张量预分配，默认存 CPU，复用网格索引缓存；长视频仍需要大量主机内存：1080p/24FPS/60秒，仅四个基础通道约 111 GiB，开启几何约 178 GiB（仅最终 float32 张量，不含输入、模型及缓存）。应先降低分辨率或短片测试；人体分块推理不等于渲染输出流式落盘。
- 原有视频/音频上传协议与编辑器基本保留，未对并发上传或多租户权限做完整安全审计；建议在可信内网使用。原始节点仍依赖实际浏览器、PyAV、OpenCV 和 FFmpeg。

## 模型存放位置（原生 ComfyUI loader）

- `models/checkpoints/sam3.1_multiplex_fp16.safetensors`（根据实际 SAM3 loader 检查目录）
- `models/detection/sam_3d_body_dinov3_bf16.safetensors`
- `models/diffusion_models/RT_detr/rt_detr_v4-x-hgnet_fp16.safetensors`（可选）
- `models/geometry_estimation/moge_3_vitg_fp16.safetensors`（可选）

## 验证状态

见 `TEST_REPORT.txt`。CPU 测试为模拟宿主接口和模拟栅格器测试，并未运行实际 SAM3 / SAM3D 模型、真实 CUDA 栅格器或浏览器交互。建议在测试环境跑完短片后再替换生产环境。

原始三个插件作者/来源及其授权不因合并改变；上传包未包含完整 LICENSE，发布或商业分发前请核对授权。

## v1.1.0 时序稳定器

目标是降低白模姿态、体型、相机位置和短时丢失带来的闪烁，不是最终 RGB 视频去闪烁。旧节点 ID/显示名/接口不变；旧工作流不自动启用稳定器。

导入 `example_workflows/SAM31_PGS_Temporal_Stabilizer.workflow.json`。已接好 Load Video 原始帧、追踪/人体分块推理、模型、稳定器和多通道输出。双人初测参数 0.35 检测阈值、2 个对象、24 FPS、5 秒。

连接：TrackBody 的 pose_data → Stabilizer.pose_data；TrackBody.track_data → Stabilizer.track_data 和 MultiChannelRender.track_data；Load SAM3D Body Model → Stabilizer.sam3d_body_model；Load Video.frames → Stabilizer.images；Stabilizer.pose_data → MultiChannelRender.pose_data。不能把原生 Smooth 接在稳定器后面；不要把生成的彩模视频作为 images。

| 参数 | 默认 | 说明 |
|---|---:|---|
| pose_strength / pose_window | 0.8 / 7 | 高斯参数平滑，快速旋转自动降低权重 |
| camera_strength / camera_window | 0.85 / 9 | 相机 XYZ 平滑，较快运镜可降低 |
| lock_body_shape / lock_body_scale | True / True | 每个镜头、每个有效槽位的参数中位数，重新计算 MHR 网格 |
| lock_focal_length | True | 镜头内共用焦距中位数；真实变焦应关闭 |
| max_missing_frames | 3 | 只补两端有效、同槽位、位移及旋转差较小的短缺帧 |
| repair_tail_frames | 1 | 接原视频才启用；只处理全片末尾全员漏检且前帧姿态较稳定的情形；0 关闭 |
| repair_outliers | True | 识别两端相近但中间跳变的相机/旋转/身体姿态 |
| rotation_threshold | 30 | 度/帧的近似欧拉角变化门限；0 禁用旋转保护 |
| scene_cut_threshold | 0.32 | 32×32 RGB 相邻帧平均差启发式检测，0 禁用自动检测 |
| cut_frames | 空 | 可手填切镜帧索引（0 起始，例如 39,112）；不会跨切镜平滑或补帧 |
| rebuild_batch_size | 32 | 原生 MHR 重建按有效人物帧分块，显存不足改 16 或 8 |

`stability_report` 与服务器日志输出 frames、slots、shots、cut_frames、invalid_slots、repaired_gap_slots、repaired_tail_slots、repaired_spike_slots、visible_slots。计数以人物×帧槽位为单位。原始 SAM3 track_data 和 Mask 不被修改；稳定后的可见性单独供 PGS 多通道渲染器使用。ID 颜色仍是无损整数 RGB。该版本不做 RGB 混合，不改变总帧数。

注意：启发式异常检测并不等于真实跟踪置信度，可能把快速动作/真实遮挡误判；复杂舞蹈可降低 pose_strength 至 0.55、pose_window 至 5，真实退出画面时关闭尾补，严重遮挡可把 max_missing_frames 改 0。切镜自动判断也不保证准确，请手工补充边界。不能修复 SAM3 本身发生的 ID 交换。MHR 重建更新 mesh、2D/3D keypoints、joint 与 model params；原始网络回归 `pred_pose_raw` 不再适用并移除，插值帧不保留原追踪 mask 或手部检测框。稳定后的 pose_data 主要面向 PGS 多通道渲染，未验证其他第三方 MHR 编辑节点。

测试：`python -m compileall -q .`；`python -m unittest discover -s tests -v`（隔离 CPU 测试，ComfyUI 原生 MHR/CUDA、PyAV 解码、浏览器 UI 仍需现场测试）。
