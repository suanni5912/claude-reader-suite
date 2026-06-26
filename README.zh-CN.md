# Claude Reader Suite（Claude 阅读器套件）

[English](./README.md) | **中文**

一个本地、离线、**零依赖**（仅使用 Python 标准库）的工具，让你直接在浏览器里阅读——并继续——你的 [Claude Code](https://claude.com/claude-code) 对话。它读取你磁盘上已有的、位于 `~/.claude/projects` 下的对话日志，并渲染成一个干净、可搜索的单页面。所有逻辑都运行在 `127.0.0.1` 上；不会上传任何内容，也绝不向外部服务器回传数据。

整个套件分为**三档（three tiers）**，从纯只读的查看器，一直到带手机通知、可远程批准的完整「对话 + 批准」控制台。请选择能满足你需求的**最小那一档**。

> 🧭 **新手建议：直接整包下下来试。** 点仓库主页绿色 **`< > Code` → Download ZIP**（整个仓库很小，三档都打包在一起），解压后进你想用的文件夹、双击里面的 `.bat` 即可：
> - **只想看历史对话** → `ClaudeReader`
> - **想在网页里聊天、开分支** → `ClaudeDeck`
> - **还想要手机推送 + 远程批准** → `ClaudeDeck-ProMax`
>
> 拿不准就直接用 **`ClaudeDeck-ProMax`**——它功能最全，而推送 / 远程批准**默认关着**、要自己打开才生效，所以开箱即用时和 `ClaudeDeck` 完全一样。

## 三个档位（Three tiers）

| 档位 | 是什么 | 优点 | 缺点 |
| --- | --- | --- | --- |
| **Claude Reader**（`./ClaudeReader`） | 对 `~/.claude/projects` 中 JSONL 的纯只读查看器 | 无页内命令执行（纯只读；唯一动作均由用户点击触发：打开终端、或把文件移入回收站）；最简单；最接近跨平台；可安全分享 | 仅查看——不能对话、分支、批准或推送 |
| **ClaudeDeck**（`./ClaudeDeck`） | 阅读器 + 页内对话 + 分支对话（branch dialogue）+ 基于能力的智能批准，完全本地 | 可在浏览器里对任意会话对话与开分支；安全的只读操作自动批准；无网络/推送面 | 需要 Windows + Edge + Claude Code CLI；批准是静态扫描，并非沙箱；单机 |
| **ClaudeDeck Pro Max**（`./ClaudeDeck-ProMax`） | 以上全部 + 手机推送（WxPusher）+ 远程批准 | 可在手机上收到通知；人不在时也能远程批准命令——**这是普通终端里跑 Claude Code 做不到的** | 暴露面最大；需配置 WxPusher；远程批准会执行 shell 命令——仅限 localhost + 共享密钥 |

> ⚠️ **页内（浏览器）对话不是一个完整的终端。** 它以无头方式运行 `claude -p`，因此**无法**使用：Workflow / 多智能体编排、`ultracode`/最高强度的多智能体路径、ToolSearch / 延迟工具（deferred tools）、后台调度（cron/循环），或外链工具。它也不能运行 JS 脚本——只能运行你批准的 shell 命令。当某个任务需要上述任意能力时，点击 **▶ 在终端中继续对话（Continue in terminal）**，即可针对该会话打开一个真正的 Claude Code 终端。

## 截图

### Claude Reader —— 纯只读查看器
在浏览器里阅读、搜索、快速跳转任意历史 Claude Code 会话。

![Claude Reader 主界面](assets/claude-reader.png)

### ClaudeDeck —— 页内对话 + 分支对话
直接在页面里接着某个会话聊，配合「按能力」的智能批准。

![ClaudeDeck](assets/claudedeck.png)

**分支对话** —— 从任意历史会话「开分支」开启一个干净的新话题，并可挑选要带过去的历史消息（避免长对话稀释模型注意力）：

![分支对话](assets/branch-dialogue.png)

### ClaudeDeck Pro Max —— 手机推送 + 远程批准

![ClaudeDeck Pro Max](assets/claudedeck-promax.png)

当某条命令需要批准时，你会在手机上收到 **WxPusher** 推送；在微信里回复 **`yes <N>`** 即可批准并让会话自动继续——哪怕人不在电脑前：

<p>
  <img src="assets/push-notification.png" alt="WxPusher 推送提醒" width="300">
  &nbsp;&nbsp;
  <img src="assets/remote-approval-wechat.jpg" alt="在微信里回复 yes N 批准" width="300">
</p>

> 📸 推送与远程批准**默认关闭**——上图是你自行开启并填入自己的 WxPusher 令牌后的效果。

## 环境要求

- **所有档位：** Python 3.7+（仅标准库——无需 `pip install` 任何东西）。
- **第 2、3 档（ClaudeDeck / Pro Max）额外需要：**
  - Windows
  - Microsoft Edge
  - 已安装并在 `PATH` 中的 Claude Code CLI（`claude`）

## 快速开始

```bash
python claude_reader.py
```

（Windows 用户也可以直接双击对应档位文件夹里的启动器 —— **`ClaudeReader.bat`**、**`ClaudeDeck.bat`** 或 **`ClaudeDeck-ProMax.bat`**。）

服务会在 `127.0.0.1` 上启动，并自动在浏览器打开：

```
http://127.0.0.1:8765/
```

请进入你想用的那一档文件夹（`ClaudeReader`、`ClaudeDeck` 或 `ClaudeDeck-ProMax`）后再运行。

## 配置

支持配置的档位会从其所在文件夹读取一个可选的 `config.json`。要创建它，请复制自带的示例文件，然后编辑你的副本：

```bash
cp config.example.json config.json
```

`config.example.json` 作为模板会被提交到仓库；而你真正的 `config.json` 已被 **gitignore 忽略**，因此你的令牌永远不会被提交。

### 通用键（所有可配置档位）

| 键 | 含义 |
| --- | --- |
| `port` | 本地服务监听的端口（默认 `8765`）。 |
| `default_cwd` | 新建对话时使用的工作目录。填 `""` 表示默认使用你的主目录（home）。 |
| `browser` | 打开哪个浏览器：`"edge"`、`"default"` 或 `"none"`（不自动打开）。 |
| `auto_approve_roots` | 在这些目录内的工作区删除操作会被自动批准的目录列表。请尽量收紧范围。 |
| `protected_paths` | 即使位于某个 `auto_approve_roots` 目录内，也**绝不**自动批准的受保护路径。 |

### Pro Max 额外键

```jsonc
{
  "push": {
    "enabled": false,
    "wxpusher": {
      "app_token": "AT_xxxxxxxxxxxxxxxx",
      "uids": ["UID_xxxxxxxxxxxx"]
    }
  },
  "remote_approve": {
    "enabled": false,
    "shared_secret": "choose-a-long-random-string"
  }
}
```

| 键 | 含义 |
| --- | --- |
| `push.enabled` | 手机推送的总开关。**默认 `false`。** |
| `push.wxpusher.app_token` | 你的 WxPusher 应用令牌（appToken）。 |
| `push.wxpusher.uids` | 接收推送的 WxPusher 用户 ID（UID）列表。 |
| `remote_approve.enabled` | 远程批准的总开关。**默认 `false`。** |
| `remote_approve.shared_secret` | 服务器与你的中继机器人之间共享的私密密钥。务必保密。 |

**如何免费获取 WxPusher 的 `app_token` / `UID`：** 访问 [wxpusher.zjiecode.com](https://wxpusher.zjiecode.com)，用微信登录，创建一个应用以获得它的 `appToken`，然后关注/扫码完成注册，即可读到你的 `UID`。

> 🔒 **推送与远程批准默认都是关闭的。** 在**你**把 `enabled` 设为 `true` 并填入**你自己的**令牌之前，不会向任何地方发送任何内容。开箱即用时，Pro Max 的行为与 ClaudeDeck 一致，没有任何网络暴露面。

## 远程批准机器人契约 + 安全

Pro Max 不会直接与微信（或任何其他聊天应用）通信。取而代之的是，由**你自己运行的一个独立机器人**——例如一个小型的微信中继——在你的手机和本地服务器之间搭桥。契约是 `127.0.0.1` 上的简单 HTTP：

- 当你在手机上回复 **`yes <N>`**（其中 `<N>` 是待批准请求的 token）时，你的机器人调用：

  ```http
  POST /api/remote/approve
  Content-Type: application/json

  {"token": "<N>", "secret": "<你的 shared_secret>"}
  ```

- 你的机器人可以通过轮询来获知有哪些请求在等待、哪些已经完成：

  ```http
  GET /api/remote/pending     # 当前正在等待批准的命令
  GET /api/remote/done        # 最近已完成的批准
  ```

> 🔒 **安全警告：** `/api/remote/approve` 端点会**执行被批准的 shell 命令**。服务器只绑定 `127.0.0.1`。**绝不要**在没有你自己的鉴权的情况下，把它暴露到局域网或公网；并且**对 `shared_secret` 严格保密**。共享密钥是横在「一个本地请求」与「命令执行」之间唯一的屏障。

## 页内对话的局限

> ⚠️ **页内（浏览器）对话不是一个完整的终端。** 它以无头方式运行 `claude -p`，因此**无法**使用：Workflow / 多智能体编排、`ultracode`/最高强度的多智能体路径、ToolSearch / 延迟工具（deferred tools）、后台调度（cron/循环），或外链工具。它也不能运行 JS 脚本——只能运行你批准的 shell 命令。当某个任务需要上述任意能力时，点击 **▶ 在终端中继续对话（Continue in terminal）**，即可针对该会话打开一个真正的 Claude Code 终端。

这正是**为什么强度（effort）下拉菜单只到 5 个档位、并排除了 `ultracode`** 的原因。`ultracode` / 最高强度模式依赖多智能体编排，而页内对话所用的无头 `claude -p` 路径无法驱动它。与其提供一个会悄无声息地失败或降级的档位，下拉菜单只暴露那些在浏览器里真正可用的强度档位。如果你需要完整的多智能体、最高强度行为，请在真正的终端里继续该会话。

## 在终端中继续 vs 页内对话

用**页内对话**来进行快速、交互式的来回：追问、给对话开分支、运行并批准简单的 shell 命令——这一切都无需离开浏览器。一旦任务需要无头路径做不到的事情，就立刻使用 **▶ 在终端中继续对话（Continue in terminal）**——多智能体编排、`ultracode`/最高强度、ToolSearch / 延迟工具、cron/后台循环、外链工具，或运行 JS 脚本。这个按钮会把完全相同的会话交接给一个真正的 Claude Code 终端，因此你不会丢失任何上下文——只会获得完整的工具集。

**反过来也成立——有些事只有页内对话能做。** 手机推送（WxPusher）和远程批准（人不在时在手机上回 `yes <N>` 批准命令）是 **ClaudeDeck Pro Max** 本地服务内置的能力，**只在它的页内对话里才有**——普通的 `claude` 终端会话（包括用「在终端中继续」打开的那个）既不会给你手机推送、也无法接受远程批准。所以：需要重型多智能体工具集时就去终端；想让自己随时能在手机上收到通知、随手批准命令时，就留在 Pro Max 的页内对话里。

## 隐私与安全说明

- **仅绑定 localhost。** 服务监听 `127.0.0.1:8765`，默认情况下其他机器无法访问。
- **无逐请求鉴权。** 该工具会通过 `127.0.0.1:8765` 暴露你**所有**的本地 Claude 对话，且没有逐请求的鉴权。在单用户机器上这没问题，但这意味着任何能访问该回环接口的人都能读取你的会话——不要在共享或多用户主机上运行它。
- **绝不回传。** 没有遥测、没有分析、没有上传。你的对话只留在你自己的磁盘上。
- **密钥不入 git。** 你真正的 `config.json`（含 WxPusher 令牌与你的共享密钥）已被 gitignore 忽略；仓库里只提交 `config.example.json`。

## 致谢 / 免责声明

本项目与 Anthropic 无任何关联，未获其认可或赞助。「Claude」是 Anthropic 的商标。这是一个独立的社区工具，用于阅读你自己的本地 Claude Code 对话文件。
