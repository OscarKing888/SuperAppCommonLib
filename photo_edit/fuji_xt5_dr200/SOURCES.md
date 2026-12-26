# X-T5 胶片模拟 · DR200 实拍拟合

SuperViewer 将 [voronkovsa/xt5-raf-develop 的胶片参数](https://github.com/voronkovsa/xt5-raf-develop/blob/85df340cbf1c4944c1a2847610b3a74ef2349cb0/models/films.f32) 离线采样为 20 份 33³ SDR sRGB LUT。来源 Tag 为 **DR200 拟合 · voronkovsa**。上游 [MIT 许可](LICENSE-voronkovsa.txt) 也保留在每份色表中。

## 数据能说明什么

[作者的采集记录](https://github.com/voronkovsa/xt5-raf-develop/blob/fa86421a549ce2f658de3d28cf1f3f574bdc4063/HANDOFF.md) 记载了同一台 X-T5、同一支镜头、日光、ISO 500、DR200 的 6 张 RAW 和每种胶片对应的机身 JPEG。作者公开了拟合参数，未发布这 6 组原片。这里使用逐像素颜色模型，无法直接核对原机 JPEG。它与 X100VI 的 DR100 色块测量、用户自己的硬件采集是独立来源。

不模拟去马赛克、降噪、锐化、颗粒及空间变化。模型在训练场景以外的表现，尤其是极端饱和色、混合光与高光裁切，仍需实拍核对。没有针对 Sony 做专门的相机间标定，也没有富士官方认证。

## 转换与复核

1. 读取固定版本的 `films.f32`，先核验 SHA-256 为 `0583ba36d4df754ff010e43fcde9b2f721dc399226ea2e135ad111cd0bdc0cf8`。按 [原始模型顺序和计算方法](https://github.com/voronkovsa/xt5-raf-develop/blob/85df340cbf1c4944c1a2847610b3a74ef2349cb0/src/lib.rs#L106-L154) 解析每款胶片的 1,292 个小端浮点数。
2. 对 35,937 个 sRGB 节点逆传递，复用 SuperViewer 内置 X-T5 色卡 PX6124 的线性校准逆矩阵，将线性 sRGB 变为已平衡相机 RGB。为 DR200 输入预留一档高光余量，在线性空间乘 0.5。这是本次移植的曝光约定，无法把 DR100 与 DR200 变成相同的拍摄条件。
3. 求出每个节点的 sRGB 输出，按红轴最快写入 `.cube`。应用仅加载色表。配方 ID 前缀为 `xt5-dr200-v1-`。在 SuperBirdTools 根目录用项目虚拟环境执行 `python -m build_tools.generate_fuji_xt5 <films.f32> <输出目录>` 即可离线重建。
4. 在 16,384 个均匀随机 RGB16 颜色上，比较实际三线性插值与独立的浮点模型计算。取每个颜色三个通道中的最大绝对差，折算为 0–255。REALA ACE 的中位数为 0.092，P95 为 0.889，最大值为 14.56。全部 20 表合计 P95 为 0.70，最大值为 34.14（Classic Neg.）。这些数字只衡量采样与插值损失。测试集使用 NumPy default_rng，种子 20261226，形状 128×128×3。
