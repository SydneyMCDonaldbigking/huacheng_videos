# 讲解模板 `templates/explainer/`

2026-11-09 按 [docs/04](../../docs/04_模板说明.md) 重建。原来的模板和私有仓库里的渲染引擎都不用了：这里从分集 YAML 到四个交付文件，一条路走完。

## 一集怎么出

在仓库根目录运行（Windows 上一律加 `-X utf8`）：

```powershell
$py = "D:\anaconda\envs\huacheng\python.exe"
& $py -X utf8 templates/explainer/build.py episodes/jz5.yaml          # 时间轴、字幕、SRT、配音配乐、两个工程
& $py -X utf8 templates/explainer/render.py build/jz5 --preview       # 540×960 预览 + 联系表，改 YAML 重来
& $py -X utf8 templates/explainer/render.py build/jz5                 # 正式出完整版和无字幕版，各带联系表
& $py -X utf8 templates/explainer/check.py build/jz5                  # docs/06 的机械检查
& $py -X utf8 templates/explainer/deliver.py --to "D:/成片_<系列名>" build/jz1 build/jz2 ...
```

改片子只改分集 YAML，然后从 `build.py` 重来。镜头预处理有缓存（`build/_shots/`），重来时只有改过的镜头会重新裁。

## 文件

| 文件 | 做什么 |
|---|---|
| `build.py` | 读分集 YAML 和配音，算时间轴，拆字幕，写 `subs.srt`、`timing.json`、`voice.wav`，混出 `mix.wav`（−15 LUFS）、`voice_clean.wav`、`music_stem.wav`，生成 `full/project.yaml` 和 `clean/project.yaml` |
| `template.py` | 素材预处理：裁成 9:16（按 `clip.x`）、统一 30 fps、按帧数精确截取，缓存到 `build/_shots/` |
| `overlay.js` | 卡片、字幕、角标、片尾卡的画法和动画，在透明画布上画 |
| `render.py` | 用 Playwright 驱动 Edge/Chromium 逐帧画叠加层，ffmpeg 合成：压暗模糊、叠加层、暗角、颗粒、淡出、编码；出联系表 |
| `check.py` | 帧数、规格、色彩标记、响度、冻帧、时长、SRT，写 `out/check.json` |
| `deliver.py` | 复制成 docs/06 的交付文件夹，写 `素材来源.md` |
| `relay.py`、`relay_far.py`、`s3.py`、`setup_far.sh` | 经 R2 中转、在 Grok Bot 的电脑上渲染：本机这边、远端那边、桶的客户端、远端装环境 |
| `make_logo.py` | 从官网 logo 抠出透明底图标 `assets/logo_icon.png` |
| `common.py` | 共用：找 ffmpeg、读 YAML、时间锚点换算 |
| `demo/` | 测试用的两集 YAML 和生成测试素材的 `make_demo.py` |

产物都在 `build/<名字>/`，成片在 `build/<名字>/out/`。`build/`、`work/`、`footage/`、`music/` 都不进 git。

## 三套样式

分集 YAML 顶层的 `style` 选样式，不写就是 `classic`：

- `classic`：绿色高亮、深墨绿圆角卡片、白字描边字幕。建筑垃圾、球团等系列都是这套。
- `brief`：「政策速读」样式，2026-12 固废监管系列首用。琥珀色笔刷高亮、炭黑方角卡片、深色字幕条，hook 右上角加描边大号集数，多了 `quote`（原文摘录）、`myth`（误区 / 正解）、`check`（打勾清单）、`steps`（步骤竖线）、`tiles`（大方块）五种卡片。角标和片尾卡还是品牌绿。

- `audit`：「报告页」样式，2026-12 环评固废系列首用。卡片画成纸页：暖白纸、深蓝黑墨字、红笔下划线、红笔勾、印章，字幕在纸条上，hook 右上角一个红色集数印章。卡片写法和 brief 一样。

写法见 [docs/03](../../docs/03_分集脚本格式.md) 的「style: brief」，样子见 [docs/04](../../docs/04_模板说明.md)。`demo/brief.yaml` 用到了所有新卡片，可以拿来试。

## 环境

```powershell
conda env create -p D:/anaconda/envs/huacheng -f templates/explainer/environment.yml
```

- Python 3.12、numpy、Pillow、PyYAML、ffmpeg（conda-forge），pip 装 Playwright。
- 浏览器：先找 Playwright 自带的 Chromium，没有就用本机的 Edge 或 Chrome，不用另外下载。
- 字体：按顺序找思源黑体（Source Han Sans SC）、Noto Sans SC（Windows 11 自带 `NotoSansSC-VF.ttf`）、微软雅黑粗体。要指定就设环境变量 `HC_FONT` 指向字体文件。
- 素材默认在仓库根目录的 `footage/<Pexels 编号>.mp4`，配乐在 `music/`；分集 YAML 可以用 `footage:`、`music_dir:` 改。

## 在 Grok Bot 的电脑上渲染

`relay.py` 把渲染交给 Grok Bot 的电脑，经 Cloudflare R2 中转（做法沿用 sop_creater 的中转）。配置在仓库根目录的 `render_server.json`（不进 git）：`r2` 一段是桶，`webhook` 一段是 routine 的地址和 `Authorization: Bearer …`。Grok 那边接受的任务格式写在 [给GrokBot_渲染任务格式.md](给GrokBot_渲染任务格式.md)。

```powershell
& $py -X utf8 templates/explainer/relay.py check                       # 只查配置和桶，不叫 Grok
& $py -X utf8 templates/explainer/relay.py ping                        # 空跑一单：第一次顺便在那边装环境（10～20 分钟）
& $py -X utf8 templates/explainer/relay.py prefetch episodes/tg/*.yaml # 让 Grok 先把这几集的 Pexels 素材下好
& $py -X utf8 templates/explainer/relay.py render build/tg1 build/tg2  # 渲染，取回 build/<名字>/out/，跑 check.py
& $py -X utf8 templates/explainer/relay.py render build/tg1 --preview  # 只出预览和联系表
```

- **素材不放本机：** 分集 YAML 写 `footage_list: 素材清单.txt`（docs/05 的格式），本机没有 `footage/<编号>.mp4` 的镜头，`build.py` 就记下它的 Pexels 下载链接，Grok 那边直接从 `videos.pexels.com` 下。镜头要 4K 版本就在 `clip` 里写 `k4: true`。
- **上传的：** 程序、`setup_far.sh`、字体、logo、配音（按内容命名，传过不再传）。配乐在本机混进 `mix.wav`，所以配乐文件要在本机。
- **出错就停：** 7 分钟没开工、5 分钟没心跳、超过 120 分钟或 Grok 报错，本机在桶里放取消标记并报原因；远端日志存到 `build/_relay_logs/`。这时可以改用本机 `render.py`。
- **测试：** `relay.py render build/jz5 --preview --simulate` 不叫 Grok，在本机扮演远端走完整个来回（真的经过 R2），用来查中转本身。
- 每叫一次算一次 Grok 的 routine 运行；配音和素材会经过 R2 和 Grok 在美国的电脑。

## 测试

```powershell
& $py -X utf8 templates/explainer/demo/make_demo.py                   # 生成测试素材到 work/demo/
& $py -X utf8 templates/explainer/build.py templates/explainer/demo/jz5.yaml
& $py -X utf8 templates/explainer/render.py build/jz5
& $py -X utf8 templates/explainer/check.py build/jz5
```

`demo/jz5.yaml` 是 docs/03 的例子原样照搬，`demo/cards.yaml` 把其余各种卡片各放一张。测试素材是程序生成的画面，配音是 Windows 自带的 Huihui，只用来测时间轴和字幕，**成片不能用**。

## 重建时自己定的参数

docs/04 只写了样子，没写数值的地方，按下面定。拿到以前交付的成片后，可以对照着改这些数。

| 项目 | 定成 | 在哪改 |
|---|---|---|
| 字幕 | 中心 y=1395，66 px 粗体，白字深色描边，一屏最多约 14 字；一句的最后一屏在句间停顿里继续显示，SRT 仍按配音时间 | `overlay.js` `captions()`，`build.py` `MAX_W` |
| 角标 | 左上角 (48, 96)，图标高 92 px，半透明深色底；片头标题卡结束后淡入 | `overlay.js` `badge()` |
| `blur` | ffmpeg `gblur`，sigma = blur × 2 | `render.py` `BLUR_SIGMA` |
| `dim` | 亮度和色度按 (1 − dim) 缩放 | `render.py` `filter_graph()` |
| 片尾背景 | 不写就压暗 0.55、模糊 3 | `build.py` |
| 暗角 0.1 | 四角最多压暗 30%，中心不变 | `render.py` `vignette_png()` |
| 颗粒 1.4 | 亮度噪声标准差约 1.4 级（ffmpeg `noise=c0s=5:c0f=t+u`，实测） | `render.py` `GRAIN_STRENGTH` |
| 配乐避让 | 第一句前 0.5 秒内从 `open_db` 降到 `duck_db`，最后一句后升回；配乐开头 0.25 秒淡入 | `build.py` `duck_curve()` |
| 响度 | 整体增益到 −15 LUFS，再过 −2 dBFS 的限幅器，真峰值约 −1.5～−2 dBTP | `build.py` |
| 无字幕版 | 也带暗角、颗粒和结尾淡出（这些算画面质感，不算叠加物）；人声和完整版同一增益 | `render.py`、`build.py` |
| 片尾卡末句 | 最后一句的 `pause` 也算，片尾卡从这个停顿之后开始 | `build.py` |
