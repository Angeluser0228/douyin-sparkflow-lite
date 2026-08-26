# SparkFlow Lite

抖音火花自动维护的精简版：用一个真浏览器模拟你自己在抖音网页版私信里打字发消息。
带一个本地网页控制台，勾好友、改消息、看日志都在网页上做。

只在自己电脑上跑，不联任何第三方服务器，cookie 也只存在本机。

参考了开源项目 [douyin-sparkflow](https://github.com/halfwaystudent/douyin-sparkflow)（MIT）
和 [douyin-auto-fire](https://github.com/BEER-BELLY-DU/douyin-auto-fire)，
页面选择器借鉴了它们，发送确认逻辑做了简化。

## 启动

需要 Python 3.10 以上，Windows / macOS / Linux 都能跑。

macOS / Linux：

```bash
git clone https://github.com/<你的用户名>/douyin-sparkflow-lite.git ~/douyin-sparkflow-lite
cd ~/douyin-sparkflow-lite
bash start.sh
```

Windows：双击 `start.bat`，或者在 PowerShell 里

```powershell
git clone https://github.com/<你的用户名>/douyin-sparkflow-lite.git
cd douyin-sparkflow-lite
.\start.bat
```

`start.bat` 不灵的话，手动敲这几行也一样（PowerShell 或 cmd 都行）：

```powershell
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m playwright install chromium
.venv\Scripts\python -m sparkflow
```

第一次会自动建虚拟环境、装依赖、下载 Chromium，要几分钟。之后再跑就是几秒。
然后浏览器打开 <http://127.0.0.1:8787>。

## 用法

1. 点「＋ 扫码登录一个账号」→ 弹出一个 Chromium 窗口 → 手机抖音扫码
2. 勾上要维护火花的好友（**勾完自动保存**）。列表里没有的名字，在搜索框输入后回车也能直接加 —— 默认的网页版私信通道是按名字点会话的，不需要好友列表里有它
3. 想刷好友列表就点「刷新好友列表」（可选，只是方便勾选）
4. 在「设置」里写好消息模板 → 保存
5. 点「立即发送一轮」，看日志确认发出去了（只发今天还没发成功的人）

排错时把设置里的「显示浏览器窗口」打开，就能看见它在页面上做什么。

想每天自动跑，可以自己定时执行 `run_once.py`（电脑得开着、并且已经登录过一次）：
macOS / Linux 用 `cron` 或 `launchd` 跑 `.venv/bin/python run_once.py`，
Windows 用「任务计划程序」跑 `.venv\Scripts\python.exe run_once.py`。

## 文件说明

| 路径 | 作用 |
| --- | --- |
| `sparkflow/douyin.py` | 浏览器自动化：登录、抓好友、创作者中心通道。**抖音改版最先坏这里** |
| `sparkflow/webchat.py` | 网页版私信通道（默认走这条，按名字点最近会话，不用滚好友列表） |
| `sparkflow/webapp.py` | 网页接口 |
| `sparkflow/templates/index.html` | 网页界面 |
| `sparkflow/store.py` | 配置和账号数据的读写 |
| `sparkflow/message.py` | 决定这条消息发什么内容 |
| `run_once.py` | 命令行跑一轮，给定时任务用 |
| `check_login.py` | 只测登录、不发消息（排错用） |
| `accounts.json` | 账号、cookie、好友名单、发送历史（**含登录凭证，别外传**，已在 `.gitignore` 里） |
| `config.json` | 设置（同样不提交，示例见 `config.example.json`） |
| `state/profiles/` | Chromium 登录态目录 |

## 注意

- 控制台只绑定 `127.0.0.1`，只有本机能打开，所以没做登录密码。**如果要放到服务器上让外网访问，必须先加认证**，否则谁打开网页都能用你的号发消息。
- `accounts.json` 里的 cookie 等于你的登录凭证，别提交到 git、别发给任何人。
- cookie 会过期（大概几周到几个月），过期后重新扫码登录一次就行。
- 这类自动化违反抖音用户协议，有被判定异常、乃至封号的风险。建议先用小号试。
  代码按原样提供，用不用、出什么后果，自己负责。

## License

MIT，见 [LICENSE](LICENSE)。
