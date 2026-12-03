# model-version-server

[![Build Docker Image](https://github.com/zhangshengsheng/model-version-server/actions/workflows/docker-build.yml/badge.svg)](https://github.com/zhangshengsheng/model-version-server/actions/workflows/docker-build.yml)

基于 `node:22-alpine` + `http-server` 的模型版本服务：对外提供静态文件服务，同时**每 2 小时自动**为服务目录下的每个模型子目录生成 `version.json`（记录 `best.onnx` 与 yaml 配置的 MD5 指纹、大小、修改时间）。

**多架构镜像**：`linux/amd64` + `linux/arm64`（GitHub Actions 自动构建，含 x86 服务器与 ARM 设备 / NAS）。

```bash
docker pull ghcr.io/zhangshengsheng/model-version-server:latest
```

## 目录结构

```
model-version-server/
├── .github/workflows/
│   └── docker-build.yml            # CI：push 到 main 自动构建 amd64+arm64 并推 GHCR
├── Dockerfile                      # 镜像定义（node:22-alpine + http-server + Python3）
├── docker-compose.yml              # 本地构建用（build: .）
├── docker-compose.fnos.yml         # 飞牛 fnOS 部署用（拉 GHCR 镜像，无需构建）
├── .dockerignore
├── app/
│   ├── entrypoint.sh               # 容器入口
│   ├── scheduler.py                # 周期调度 + http-server 守护
│   ├── version_scanner.py          # 扫描核心：生成 version.json
│   ├── access_gate.py              # URL 门禁：前置反向代理
│   └── web_auth.py                 # 登录认证 + 图形验证码
└── tests/
    ├── test_version_scanner.py     # 扫描器自测（24 项断言）
    ├── test_access_gate.py         # 门禁逻辑自测（20 项断言）
    └── test_auth.py                # 登录/初始化/验证码自测（45 项断言）
```

## 快速开始

```bash
# 1. 本地构建
docker compose build

# 2. 启动
docker compose up -d

# 3. 看日志
docker compose logs -f
```

启动后立刻访问 <http://localhost:8080>，首次会进入初始化页，设置管理员账号密码后即可浏览服务目录与各模型子目录下的 `version.json`。

## 飞牛 fnOS 部署

镜像已由 GitHub Actions 自动构建为双架构（amd64 + arm64），NAS 上**无需构建**，直接拉取运行。

### 方式一：Compose 界面（推荐）

1. 打开飞牛 **Docker -> Compose -> 新建项目**
2. 粘贴仓库里的 `docker-compose.fnos.yml` 内容
3. **把 `volumes` 里的路径改成你飞牛上实际存放模型的目录**，例如 `/vol1/1000/docker/model-version-server/models`
4. 点部署即可

### 方式二：SSH 命令行

```bash
# 1. 准备模型目录与账号配置目录（按你的实际路径调整）
mkdir -p /vol1/1000/docker/model-version-server/models
mkdir -p /vol1/1000/docker/model-version-server/data

# 2. 下载 compose 文件并启动
cd /vol1/1000/docker/model-version-server
curl -O https://raw.githubusercontent.com/zhangshengsheng/model-version-server/main/docker-compose.fnos.yml
docker compose -f docker-compose.fnos.yml up -d

# 3. 查看日志
docker compose -f docker-compose.fnos.yml logs -f
```

部署成功后，浏览器访问 `http://<飞牛IP>:8080`，首次进入初始化页设置管理员账号密码，之后登录即可浏览模型目录与 version.json。

### 国内 NAS 拉取 ghcr.io 慢或失败

ghcr.io 在国内直连不稳定，两种解决方式：

1. **给飞牛的 Docker 配镜像加速**（fnOS 的 Docker 设置里有「镜像加速」项，填入可用的加速地址）
2. **本地电脑导出再导入 NAS**（利用本仓库发布的 tar 包思路）：

```bash
# 在能顺畅访问 ghcr.io 的机器上（如你的 Windows + 代理）
docker pull ghcr.io/zhangshengsheng/model-version-server:latest
docker save -o mvs.tar ghcr.io/zhangshengsheng/model-version-server:latest
# 把 mvs.tar 拷到飞牛上
docker load -i /vol1/1000/docker/model-version-server/mvs.tar
```

> 注意：拉取时必须指定与 NAS 架构一致的镜像。飞牛 x86 版拉 amd64、ARM 版拉 arm64。不确定架构可在 NAS 上执行 `uname -m`：`x86_64` = amd64，`aarch64` = arm64。

## 配置项

全部通过 `docker-compose.yml` 的 `environment` 注入：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `SCAN_ROOT` | `/public` | 扫描根目录（同时是服务根目录） |
| `HTTP_PORT` | `8080` | 服务端口 |
| `HTTP_BIND` | `0.0.0.0` | 监听地址 |
| `SCAN_INTERVAL_HOURS` | `2` | **扫描间隔（小时）**，支持小数（如 `0.5` 表示每 30 分钟） |
| `RUN_ON_START` | `1` | 启动时先立即扫一次，保证 `version.json` 立刻可用 |
| `TZ` | `Asia/Shanghai` | 容器时区，影响 `version.json` 里的时间戳 |
| `AUTH_ENABLED` | `1` | 设为 `0` **关闭登录验证**，退化为纯静态服务 |
| `AUTH_CONFIG` | `/data/auth.json` | 初始化后的账号文件（PBKDF2 哈希），需挂载持久化目录 |
| `AUTH_USER` | 空 | 可选：用环境变量固定登录用户名，优先级高于初始化页 |
| `AUTH_PASSWORD` | 空 | 可选：与 `AUTH_USER` 成对设置 |
| `AUTH_SECRET` | 空 | 会话 Cookie 签名密钥；留空则由账号派生（重启后会话仍有效） |
| `AUTH_SESSION_HOURS` | `12` | 登录有效期（小时） |
| `AUTH_CAPTCHA_TTL` | `120` | 验证码有效期（秒） |
| `MODEL_NAME` | `best.onnx` | 模型文件名 |
| `OUTPUT_NAME` | `version.json` | 输出文件名 |
| `SCAN_EXCLUDE` | 见下 | 排除的目录名，逗号分隔 |
| `GATE_PARAM` | 空（默认关闭） | 门禁校验的 query 参数名；**留空则关闭门禁** |
| `GATE_VALUE` | 空 | 该参数的期望值；留空表示只校验参数存在、不校验值 |
| `GATE_ALLOW_PATHS` | 空 | 免校验路径，逗号分隔（如 `/health,/favicon.ico`） |
| `GATE_HIDE_ROOT` | 空 | 设为 `1` 隐藏根目录：访问 `/` 直接返回 404，只有具体模型路径可访问 |
| `GATE_LISTEN_HOST` / `GATE_LISTEN_PORT` | `0.0.0.0` / `8080` | 门禁对外监听 |
| `GATE_UPSTREAM_HOST` / `GATE_UPSTREAM_PORT` | `127.0.0.1` / `8081` | 上游 http-server 地址（仅本机） |

**修改扫描间隔**：改 `SCAN_INTERVAL_HOURS`（单位小时，可写小数），然后 `docker compose up -d` 重建容器即可。

**更换宿主机目录**：改 `docker-compose.yml` 里的 `volumes` 映射，例如：

```yaml
volumes:
  - "D:/数据集/★模型:/public"
```

Windows 路径建议用正斜杠。中文、`★` 等非 ASCII 字符已实测可用。

## 产出格式

每个同时包含 `best.onnx` 和 yaml 配置的目录会生成一个 `version.json`：

```json
{
    "folder_name": "yolov8n-detect",
    "model": {
        "file_name": "best.onnx",
        "file_size_kb": 2.0,
        "last_modified": "2026-10-21 10:13:27",
        "md5": "604f7a282acf1c8803e0b2c2978525e5"
    },
    "config": {
        "file_name": "args.yaml",
        "file_size_kb": 0.02,
        "last_modified": "2026-10-21 10:13:27",
        "md5": "d8d18283076d5df5ec06adde0518ca3d"
    },
    "version_generated_at": "2026-10-21 10:16:16",
    "changed": true,
    "version": "d11e5a9466e3"
}
```

相比原始脚本新增的字段：

- `changed` — 与上次扫描相比，模型或配置的 MD5 是否变化。可用于判断"是否发布了新版本"。
- `previous_version_generated_at` — 上次扫描时间（仅在 `changed` 为 `false` 时出现于对比场景）。
- `version` — 由 `folder_name + model.md5 + config.md5` 派生的 12 位指纹，**内容不变则指纹恒定**，适合做客户端缓存键。

## 相对原始脚本的改进

1. **yaml 选取确定性** — 同一目录有多个 yaml 时，按 `args.yaml` → `config.yaml` → `default.yaml` → `data.yaml` → `hyp.yaml` → 字典序选取。原版用 `os.listdir` 遍历，结果随文件系统顺序变化，会导致 md5 忽变忽变。
2. **原子写入** — 先写临时文件再 `rename`，避免 http-server 读到半截 JSON。
3. **MD5 分块读取** — 大 onnx 文件不会占满内存。
4. **变化检测** — 新增 `changed` 与 `version` 字段，区分"定时重写"与"内容真的变了"。
5. **目录排除** — 默认跳过 `node_modules`、`.git`、`.venv`、`tmp` 等目录。
6. **断点续跑** — 单个目录出错只记录日志，不中断整轮扫描。

## 登录认证与验证码

首次部署后**没有默认账号**，第一次访问任意页面会进入初始化页，设置管理员用户名和密码（含图形验证码）：

```text
http://<host>:8080/  ->  /__auth/setup
```

初始化完成后账号以 **PBKDF2 哈希**写入 `/data/auth.json`（compose 已把 `/data` 挂载到持久化目录），提交后自动登录。之后访问任何模型目录都需先登录：

- 输入**用户名 + 密码 + 图形验证码**，验证码点击图片可刷新
- 登录成功后写入 `HttpOnly` 签名 Cookie，默认 12 小时有效
- 未登录访问页面会跳转登录页，程序化请求（POST 等）返回 401
- 登录失败返回 401 并换一张新验证码，同时延迟 0.3 秒，降低爆破速度

**关闭登录验证**：把 `AUTH_ENABLED` 设为 `"0"`（也支持 `false`/`no`/`off`），容器会退化为纯静态服务，访问无需登录，`/data/auth.json` 保留但不生效：

```yaml
AUTH_ENABLED: "0"
```

重新开启时改回 `"1"` 即可，已有账号继续有效。

**重置密码 / 换账号**：删除 `/data/auth.json`（飞牛上即 `.../model-version-server/data/auth.json`），重启容器后会重新进入初始化页。密码只存哈希，无法从文件反推。

**用环境变量固定账号**（可选）：设置 `AUTH_USER` / `AUTH_PASSWORD` 后优先级高于配置文件，初始化页不再出现，适合无人值守部署：

```yaml
AUTH_USER: "admin"
AUTH_PASSWORD: "改成你的强密码"
```

实现上**仍然只用标准库**：验证码是纯 Python 直接生成的 PNG（5x7 点阵 + 随机位移/干扰线/噪点），不依赖 Pillow 或字体文件；会话 Cookie 为 HMAC-SHA256 签名，服务端无状态，容器重启不影响已登录会话（除非改了账号密码或 `AUTH_SECRET`）。

**下游程序免登录**：如果同时配置了 `GATE_PARAM` / `GATE_VALUE`，带正确 token 的请求仍然直接放行，方便客户端拉取 `version.json`：

```yaml
AUTH_USER: "admin"
AUTH_PASSWORD: "strong-pass"
GATE_PARAM: "token"
GATE_VALUE: "secret123"
```

```text
http://<host>:8080/m1/version.json?token=secret123   # 程序直接访问，无需登录
```

免校验路径 `GATE_ALLOW_PATHS` 在登录模式下同样生效（如 `/health`）。

## URL 门禁

`http-server` 本身是纯静态文件服务，不支持任何 URL 校验。因此在它前面加了一层门禁（`app/access_gate.py`），用标准库实现的反向代理：

```
客户端 --(带 ?token=xxx)--> 门禁(:8080) --校验通过--> http-server(:8081，仅本机)
```

- **带正确参数** → 原样转发，响应头、状态码、ETag/304、Range 全部透传
- **缺参数或参数不对** → 返回 **404 空页面**（对外完全不可见，也不透露"此处需要鉴权"）

### 配置

门禁**默认关闭**，不配置任何 `GATE_*` 就是纯静态服务，开箱即用。

需要门禁时，在 `docker-compose.yml` 的 `environment` 中取消注释并填入：

```yaml
GATE_PARAM: "token"          # 校验的参数名
GATE_VALUE: "secret123"      # 期望值；留空 = 只校验参数存在
GATE_ALLOW_PATHS: "/health"  # 免校验路径，逗号分隔
```

生效后的访问方式：

```
http://<host>:8080/?token=secret123              # 放行
http://<host>:8080/m1/version.json?token=secret123  # 放行
http://<host>:8080/                               # 404 空页面
http://<host>:8080/?token=wrong                   # 404 空页面
```

### 隐藏根目录

不想让浏览器直接打开站点根路径看到模型目录列表（避免泄露目录名）时，开启：

```yaml
GATE_HIDE_ROOT: "1"
```

开启后访问 `/` 一律返回 404 空页面（无论是否登录），只有具体路径可用：

```
http://<host>:8080/          # 404 空页面
http://<host>:8080/口袋/      # 正常浏览该模型目录
http://<host>:8080/m1/version.json  # 正常
```

登录入口不受影响，仍可通过 `http://<host>:8080/__auth/login` 直接访问。
关闭时把 `GATE_HIDE_ROOT` 留空或设为 `0`，根目录恢复显示。

**无需登录/token 也生效**：仅开启 `GATE_HIDE_ROOT`（`AUTH_ENABLED=0` 且未配置 `GATE_PARAM`）时，门禁会以纯反向代理模式运行——不校验登录，只负责把 `/` 变成 404，其余路径全部放行。

**关闭门禁**：把 `GATE_PARAM` 设为空字符串，容器退化为纯静态服务（http-server 直接对外监听 8080）。

### 下游程序如何探测

门禁完整透传 `ETag`，所以你的下游程序仍能用条件请求低成本轮询：

```python
resp = requests.get(BASE + "/m1/version.json?token=" + TOKEN,
                    headers={"If-None-Match": cached_etag})
if resp.status_code == 304:
    pass                                   # 模型没变
elif resp.json()["model"]["md5"] != cached_md5:
    download_onnx()                        # md5 变了，去拉新的
```

### 实现说明

- **仅用标准库**，无需额外装包（`inotify-tools`、`nginx` 都不需要）
- **流式转发**：大文件（onnx 动辄几百 MB）按 64KB 分块透传，不会整份读进内存。实测 80MB 文件转发时门禁进程 RSS 仅 13MB
- **兼容 Python 3.6+**：标准库的 `ThreadingHTTPServer` 是 3.7+ 才有的，故用 `socketserver.ThreadingMixIn` + `HTTPServer` 自行组合（当前镜像内为 Python 3.12，写法保持向后兼容）
- **剥离逐跳首部**（`Connection`、`Transfer-Encoding` 等），避免 keep-alive 连接串味
- 被拦截的请求会记入日志，便于排查：

```
[gate] 拒绝 GET /m1/version.json (原因: missing_param)
```

## 手动触发扫描

不必等到下一次定时扫描：

```bash
# 容器内立即执行一次
docker compose exec model-version-server python3 /app/version_scanner.py --root /public

# 只看会改哪些，不写文件
docker compose exec model-version-server python3 /app/version_scanner.py --root /public --dry-run
```

## 运行自测

```bash
python tests/test_version_scanner.py   # 扫描器：24 项
python tests/test_access_gate.py       # 门禁：30 项
python tests/test_auth.py              # 登录/初始化/验证码：45 项
```

扫描器覆盖：正常目录、嵌套目录、缺 yaml、缺 onnx、多 yaml、目录排除、二次扫描未变更、模型变更后指纹改变、dry-run 不写文件、原子写入无残留、根目录不存在报错。

门禁覆盖：正确/错误/缺失参数、多值参数、只校验存在性、关闭门禁、免校验路径前缀匹配、自定义参数名、URL 编码值、隐藏根目录。

## 实现说明

- **底包**：官方 `node:22-alpine`（真实的 amd64 / arm64 多架构），构建时安装 `http-server@14`、`python3`、`tzdata`，`ENTRYPOINT` 为调度器脚本。
- **为什么不沿用 `danjellz/http-server`**：该镜像只有 amd64，buildx 仍会产出 arm64 标签但里面是 amd64 二进制，ARM 设备上会报 `exec format error`。现在 CI 会实际运行两种架构的镜像做校验。
- **不依赖 crond**：调度由 Python 进程内的 `scheduler.py` 完成，容器时区通过 `tzdata` + `TZ` 生效，日志直接进 `docker logs`。
- **http-server 守护**：独立看护线程每 10 秒检查一次，进程意外退出即自动拉起（不依赖扫描周期，否则服务中断可能持续到下次扫描）。
- **优雅退出**：所有等待均按 1 秒粒度轮询，收到 `SIGTERM` 后约 2 秒内退出，避免 `docker stop` 超时被强杀。
- **http-server 参数**：使用 `-p <port> -a <bind> -c-1 --cors`。`-c-1` 关闭缓存，确保 `version.json` 变更后客户端能立即取到新内容。

## 常见问题

**ARM 设备报 `exec /app/entrypoint.sh: exec format error`？**
旧镜像基于只有 amd64 的 `danjellz/http-server`，arm64 标签里实际是 amd64 二进制。拉取新版镜像（基于真正的多架构底包 `node:22-alpine`）即可：

```bash
docker compose pull && docker compose up -d
```

可在设备上执行 `uname -m` 确认架构（`aarch64` 为 arm64），容器内也可用 `docker compose exec model-version-server uname -m` 核对。

**扫描命中 0 个目录？**
检查目录里是否同时存在 `best.onnx` 和 `.yaml`/`.yml`。`best.onnx` 之外的名字需通过 `MODEL_NAME` 指定。

**Windows 下 `docker run -v` 路径被截断？**
在 Git Bash 中 POSIX 路径会被 Git 自动转换，导致 `;D` 混入挂载源。解决办法：使用原生 Windows 路径并设置 `MSYS_NO_PATHCONV=1`，例如：

```bash
MSYS_NO_PATHCONV=1 docker run -v "D:/数据集/★模型:/public" ...
```

用 `docker compose up -d` 则不受此影响（compose 自己处理路径）。

**端口 8080 被占用？**
改 `docker-compose.yml` 里的 `ports` 映射，例如 `"9090:8080"`，容器内端口无需改动。

**想改用宿主机已有的 Python 直接跑？**
`version_scanner.py` 无第三方依赖，可直接运行：

```bash
python app/version_scanner.py --root "D:\数据集\★模型"
```
