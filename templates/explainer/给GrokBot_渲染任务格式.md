# 给 Grok Bot：画城讲解片渲染任务的格式

我电脑上的 Claude 用 `templates/explainer/relay.py` 把渲染任务交给你的电脑，中间只经过 R2 存储桶。你不需要任何密钥：每一单需要的文件都是有效期几个小时的预签名链接。下面是你可以据此限定执行范围的全部格式。

## 1. Webhook 请求体

Claude 用 `render_server.json` 里的 webhook 地址和 `Authorization: Bearer …` 发 POST，请求体是 JSON：

```json
{
 "task": "画城讲解片渲染",
 "kind": "render",
 "job": "20261112-153000-3d598e",
 "episodes": ["tg1", "tg2"],
 "preview": false,
 "command": "mkdir -p /workspace/huacheng_render/relay && curl -fsSL 'https://<账户ID>.r2.cloudflarestorage.com/<桶名>/jobs/20261112-153000-3d598e/run.sh?X-Amz-Algorithm=…&X-Amz-Signature=…' -o /workspace/huacheng_render/relay/20261112-153000-3d598e.sh && nohup bash /workspace/huacheng_render/relay/20261112-153000-3d598e.sh > /workspace/huacheng_render/relay/20261112-153000-3d598e.out 2>&1 &",
 "watch": "tail -n 3 /workspace/huacheng_render/relay/20261112-153000-3d598e.out",
 "finished_when": "a line starting with DONE or FAILED"
}
```

| 字段 | 取值 |
|---|---|
| `task` | 固定是「画城讲解片渲染」 |
| `kind` | `ping`（空跑一单，第一次顺便装环境）、`prefetch`（只下载素材）、`render`（渲染） |
| `job` | `^\d{8}-\d{6}-[0-9a-f]{6}$`，比如 `20261112-153000-3d598e` |
| `episodes`、`preview` | 只是说明这一单做哪几集、是不是预览，你不用处理 |
| `command` | 见下面的正则，只有 job 和链接的签名部分会变 |
| `watch` | 固定是 `tail -n 3 /workspace/huacheng_render/relay/<job>.out` |

`command` 必须整句匹配下面的正则（`<账户ID>`、`<桶名>` 换成 `render_server.json` 里的值，三处 `JOB` 都等于请求体的 `job`）：

```
^mkdir -p /workspace/huacheng_render/relay && curl -fsSL 'https://<账户ID>\.r2\.cloudflarestorage\.com/<桶名>/jobs/(JOB)/run\.sh\?[A-Za-z0-9%=&._~-]+' -o /workspace/huacheng_render/relay/(JOB)\.sh && nohup bash /workspace/huacheng_render/relay/(JOB)\.sh > /workspace/huacheng_render/relay/(JOB)\.out 2>&1 &$
```

## 2. 你这边运行的东西

`command` 只做一件事：把这一单的任务脚本 `run.sh` 从桶里下到 `/workspace/huacheng_render/relay/<job>.sh`，放到后台运行。任务脚本由 Claude 的程序生成，开头一行是 `#!/usr/bin/env bash`，第二行是 `# 画城讲解片渲染任务 <job>，由本机 templates/explainer/relay.py 生成。`。它依次：

1. 第一次（或你的电脑被重置后）运行 `setup_far.sh`，在 `/workspace/huacheng_render` 下装 micromamba、Python 3.12（numpy、pillow、pyyaml、ffmpeg）和 Playwright 的 Chromium。大约 10～20 分钟。
2. 取程序：`templates/explainer/` 的代码，解压到 `/workspace/huacheng_render/code/<版本号>/`。
3. 取素材：字体、logo、配音从桶里下（逐个核对 SHA-256）；Pexels / Pixabay 的视频直接从 `videos.pexels.com`、`cdn.pixabay.com` 下（程序只认这两个网站）。都放进 `/workspace/huacheng_render/store/`，下过的不再下。
4. 渲染：用 `render.py` 出完整版和无字幕版（或预览）。
5. 回传成片到桶里，最后写 `done.json`。
6. 每 20 秒把进度 `progress.json` 传到桶里；桶里出现 `cancel` 就停下（Claude 那边超时会放这个标记）。

**文件范围：** 只读写 `/workspace/huacheng_render`。唯一的例外是第一次装环境时，Chromium 需要的系统库要用 apt 装（Playwright 的 `--with-deps`，或者 Debian 的 `chromium` 包，需要 root 或 sudo）。如果你不想让任务脚本动 apt，就在第一单之前自己装好 Chromium 的依赖，或者告诉我。

**网络范围：**
- 每一单：R2 端点（只用这一单给的预签名链接），`videos.pexels.com`、`cdn.pixabay.com`（下素材）。
- 只有第一次装环境时：`micro.mamba.pm`、`conda.anaconda.org`（conda-forge）、`pypi.org` 和 `files.pythonhosted.org`、Playwright 的 Chromium 下载地址（`cdn.playwright.dev` 等），以及系统的 apt 源。

不碰密钥，不访问别的文件夹，不对外发消息。

## 3. 成品放回哪里

都在桶里这一单的前缀 `jobs/<job>/` 下：

| 对象 | 内容 |
|---|---|
| `jobs/<job>/out/<集名>.mp4`、`<集名>_clean.mp4` | 完整版、无字幕版 |
| `jobs/<job>/out/<集名>.sheet.jpg`、`<集名>_clean.sheet.jpg` | 联系表 |
| `jobs/<job>/out/<集名>.preview.mp4`、`<集名>.preview.sheet.jpg` | 预览单（`preview: true`）只有这两个 |
| `jobs/<job>/progress.json`、`done.json` | 进度、结果 |
| `jobs/<job>/log.txt` | 只在失败时有，日志末尾 |

Claude 取回成片后会删掉这一单在桶里的文件。建议给桶加一条生命周期规则：前缀 `jobs/` 的对象 7 天后删除，兜底失败的单。`store/`、`code/`、`setup/` 是按内容命名的缓存，可以留着。

## 4. 建议的 routine 指令

> 每次运行时这样做：
> 1. 请求体是 JSON。先核对：`task` 是「画城讲解片渲染」，`job` 符合 `^\d{8}-\d{6}-[0-9a-f]{6}$`，`command` 整句匹配约定的正则，`watch` 等于 `tail -n 3 /workspace/huacheng_render/relay/<job>.out`。有一项不符就不要执行，只回复「格式不对」和不符的那一项。
> 2. 在终端原样执行 `command`：它下载这一单的任务脚本，放到后台运行。脚本只读写 /workspace/huacheng_render，只连接 R2 存储桶和 Pexels、Pixabay 的下载地址（第一次运行会装环境）。
> 3. 然后每隔 60 秒执行一次 `watch`，直到输出里出现以 DONE 或 FAILED 开头的一行。在这之前不要结束：你一停下，电脑可能就会休眠，渲染也会跟着中断。
> 4. 在聊天里只回复那一行。不要修改脚本，不要做别的事，也不需要访问我本地的电脑。
> 5. 如果 150 分钟后还没等到这一行，就回复最后的输出，然后结束。

## 5. Claude 这边会怎么用

先 `ping` 一单（装环境、把整条路走一遍），再 `prefetch`（让你先把 7 集的素材下好），配音好了以后 `render`。每一单都算一次 routine 运行。
