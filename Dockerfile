# 基于 danjellz/http-server:latest（Alpine 3.8 + node http-server）
# 在其上叠加：Python3 运行时 + 周期性模型版本扫描调度器
FROM danjellz/http-server:latest

LABEL maintainer="zhangs"
LABEL org.opencontainers.image.title="model-version-server"
LABEL org.opencontainers.image.description="http-server + 周期性自动生成模型目录 version.json"

# 时区：影响 version.json 里的时间戳（容器内本地时区）
ENV TZ=Asia/Shanghai \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SCAN_ROOT=/public \
    HTTP_PORT=8080 \
    HTTP_BIND=0.0.0.0 \
    SCAN_INTERVAL_HOURS=2 \
    RUN_ON_START=1 \
    MODEL_NAME=best.onnx \
    OUTPUT_NAME=version.json \
    GATE_PARAM= \
    GATE_VALUE= \
    GATE_ALLOW_PATHS= \
    GATE_LISTEN_HOST=0.0.0.0 \
    GATE_LISTEN_PORT=8080 \
    GATE_UPSTREAM_HOST=127.0.0.1 \
    GATE_UPSTREAM_PORT=8081

# python3：跑扫描脚本；tzdata：让 TZ 生效，容器内时间与宿主一致
# 底包为 EOL 的 Alpine 3.8，其仓库索引已过期，必须先 apk update 才能装包
RUN apk update \
    && apk add --no-cache python3 tzdata \
    && cp "/usr/share/zoneinfo/${TZ}" /etc/localtime \
    && echo "${TZ}" > /etc/timezone

WORKDIR /app

COPY app/version_scanner.py /app/version_scanner.py
COPY app/scheduler.py /app/scheduler.py
COPY app/access_gate.py /app/access_gate.py
COPY app/web_auth.py /app/web_auth.py
COPY app/entrypoint.sh /app/entrypoint.sh

RUN chmod +x /app/entrypoint.sh \
    && python3 -c "import py_compile,sys; py_compile.compile('/app/version_scanner.py', doraise=True); py_compile.compile('/app/scheduler.py', doraise=True); py_compile.compile('/app/access_gate.py', doraise=True); py_compile.compile('/app/web_auth.py', doraise=True)"

# 服务根目录：与原镜像一致，挂载点即扫描根目录
WORKDIR /public

EXPOSE 8080

# 入口脚本同时负责：拉起 http-server + 周期扫描调度
ENTRYPOINT ["/app/entrypoint.sh"]
