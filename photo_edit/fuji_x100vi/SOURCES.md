# 富士 X100VI 胶片模拟

这 20 款 33³ LUT 来自 RAWmakase 作者用 X100VI 实测的[原始色块均值](https://github.com/pch/rawmakase/blob/057a553db802d91ef2f5214962ac3c7b1931702a/scripts/film-looks/x100vi/lattice.npz)。[采集记录](https://github.com/pch/rawmakase/blob/057a553db802d91ef2f5214962ac3c7b1931702a/scripts/film-looks/README.md#x100vi-capture)中的机身固件为 1.32，使用 ISO 125、DR100 和零白平衡偏移。RAWmakase contributors 的 [MIT 许可](LICENSE-RAWmakase.txt)也保留在每个色表内。

## 转换方法

1. 依照数据中的 `kind` 恢复每种模拟的 35,937 个网格点。各色块的相机 JPEG 均值除以 65,280 得到归一化输出。
2. 将 SDR sRGB 网格解码到线性空间，使用 [LibRaw 0.22.0 的 X100VI 颜色矩阵](https://github.com/LibRaw/LibRaw/blob/0.22.0/src/tables/colordata.cpp#L449-L450)和 D65 白点，换算到归一化的白平衡相机 RGB。
3. 按原网格的 2.2 次幂间距定位，用三次样条插值，限制在 0–1 范围，按红轴最快写入 `.cube`。SuperViewer 显影时，在 RGB16 的 SDR sRGB 图像上使用三线性插值。

这些色表由实测结果独立转换，未经富士官方认证。它们同时改变颜色与明暗，不包含索尼机身配对校准、局部色调映射、锐化、降噪或颗粒。先在标准 RAW 显影上单独使用，避免与已有风格重复叠加。高饱和色和接近裁切的区域可能有较大偏差。

## 校验

- 上游 `lattice.npz` 的 SHA-256 为 `9bf99495d63ccfad6513bc287438b666caa4c7544b0cd6c672fbf655e2a1646b`。
- 试用包中的 `X100VI-REALA-ACE-sRGB-33.cube` 等文件按 `x100vi-<原始数据键>.cube` 重命名，字节未变。[回归测试](../../tests/test_brand_luts.py)核对每份文件的 SHA-256、RGB 轴顺序和两处渲染入口的结果。
- 转换时用未参与建表的 6 种 sRGB 色域内参考色验证，每种取 48 次测量的平均值。REALA ACE 的最大通道绝对差按 0–255 计，中位数约 0.69，最大值约 1.10。该检查只反映色表重采样与回读误差，无法衡量两台相机的实拍相似度。
