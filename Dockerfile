# =============================================================================
# nas-tools 本地打包镜像
#
# 本 Dockerfile 参考并沿用 docker/ 目录下官方文件的约定：
#   - ENV 变量名与 docker/Dockerfile 保持一致
#     （WORKDIR / NASTOOL_CONFIG / PUID / PGID / UMASK / TZ / NASTOOL_* 等）
#   - 复用 docker/entrypoint.sh：PUID/PGID 降权、UMASK、pm2-runtime 启动 run.py
#   - 延续 “把 ${WORKDIR}/ 写入 site-packages/nas-tools.pth” 的 third_party 导入机制
#   - 系统软件包按 package_list.txt 逐项映射为 Debian 等价包
#
# 与官方镜像的区别（本镜像是“本地源码固化”版）：
#   - 基础镜像用 python:3.10-slim-bookworm，与当前 conda 环境
#     （nastools，Python 3.10.0）保持一致，保证依赖兼容
#   - Python 依赖取自当前环境 `pip freeze` 生成的 requirements.docker.txt
#   - 直接把本工程 COPY 进镜像，不联网从 GitHub clone
#   - 因此 NASTOOL_AUTO_UPDATE 必须为 false（本镜像不含 apk 自动升级流程）
#
# 构建（工程根目录执行，注意最后有个点）：
#   docker build -t nastools-custom:0.1 .
#
# 依赖安装默认走国内镜像站（pip=清华、npm=npmmirror、apt=清华）。
# 如需官方源（海外构建等），把对应 build-arg 置空/改回官方：
#   docker build --build-arg PYPI_MIRROR= \
#                --build-arg NPM_REGISTRY= \
#                --build-arg DEBIAN_MIRROR=deb.debian.org \
#                -t nastools-custom:0.1 .
#
# 运行（与 docker/readme.md 一致）：
#   docker run -d --name nas-tools --hostname nas-tools \
#     -p 3000:3000 \
#     -v /宿主机/config:/config \
#     -v /你的媒体目录:/容器内可见目录 \
#     -e PUID=$(id -u) -e PGID=$(id -g) -e UMASK=000 \
#     -e NASTOOL_AUTO_UPDATE=false \
#     nastools-custom:0.1
# =============================================================================
FROM python:3.10-slim-bookworm

# ---------------------------------------------------------------
# 国内镜像源（构建时可用 --build-arg 覆盖，见文件头说明）
# ---------------------------------------------------------------
ARG PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple
ARG NPM_REGISTRY=https://registry.npmmirror.com
ARG DEBIAN_MIRROR=mirrors.tuna.tsinghua.edu.cn

ENV LANG="C.UTF-8" \
    TZ="Asia/Shanghai" \
    NASTOOL_CONFIG="/config/config.yaml" \
    NASTOOL_AUTO_UPDATE=false \
    NASTOOL_CN_UPDATE=false \
    NASTOOL_VERSION=custom \
    PS1="\u@\h:\w \$ " \
    REPO_URL="https://github.com/wangyan/nas-tools.git" \
    PYPI_MIRROR=${PYPI_MIRROR} \
    PUID=0 \
    PGID=0 \
    UMASK=000 \
    WORKDIR="/nas-tools" \
    DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 系统依赖（package_list.txt 的 Debian 等价包）
#   git / gcc / g++ / make / python3-dev / libxml2-dev / libxslt1-dev ：源码编译
#   chromium + chromedriver + xvfb ：浏览器仿真（ChromeHelper）
#   ffmpeg ：媒体处理；rclone ：网盘转移（mc 见下一个 RUN，可选）
#   inotify-tools ：目录监控；dumb-init ：容器 PID1；nodejs/npm ：pm2-runtime
#   gosu ：替代 alpine 的 su-exec（docker/entrypoint.sh 里用到 su-exec）
# apt 换国内源：bookworm 用 /etc/apt/sources.list；DEBIAN_MIRROR=deb.debian.org 则保持官方源
RUN if [ -n "${DEBIAN_MIRROR}" ] \
       && [ "${DEBIAN_MIRROR}" != "deb.debian.org" ] \
       && [ -f /etc/apt/sources.list ]; then \
        sed -i -e "s|deb.debian.org|${DEBIAN_MIRROR}|g" \
               -e "s|security.debian.org|${DEBIAN_MIRROR}|g" \
            /etc/apt/sources.list; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        wget \
        git \
        tzdata \
        zip \
        unzip \
        procps \
        inotify-tools \
        dumb-init \
        gosu \
        nodejs \
        npm \
        ffmpeg \
        rclone \
        fuse3 \
        xvfb \
        chromium \
        fonts-liberation \
        gcc \
        g++ \
        make \
        python3-dev \
        libxml2-dev \
        libxslt1-dev \
        libffi-dev \
        libssl-dev \
        zlib1g-dev \
        libjpeg-dev \
        libpng-dev \
    && (apt-get install -y --no-install-recommends chromium-driver \
        || apt-get install -y --no-install-recommends chromium-chromedriver \
        || echo "warn: no chromium driver package, webdriver-manager will handle it") \
    && ln -snf /usr/share/zoneinfo/${TZ} /etc/localtime \
    && echo "${TZ}" > /etc/timezone \
    && if [ -n "${NPM_REGISTRY}" ]; then npm config set registry "${NPM_REGISTRY}"; fi \
    && npm install pm2 -g \
    && rm -rf /var/lib/apt/lists/* /root/.npm

# minio 客户端 mc（仅 filetransfer 的 minio/miniocopy 模式需要）。
# 官方 dl.min.io 的 release 路径可能返回 410，这里做兜底并允许失败，不阻断构建。
# 若最终未安装 mc，请改用 rclone/rclonecopy 转移模式。
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) mc_arch=amd64 ;; \
      arm64) mc_arch=arm64 ;; \
      *)     mc_arch=amd64 ;; \
    esac; \
    ok=0; \
    if curl -fsSL "https://dl.min.io/client/mc/release/linux-${mc_arch}/mc" -o /tmp/mc 2>/dev/null; then ok=1; fi; \
    if [ "$ok" = "0" ] && [ "$mc_arch" = "amd64" ]; then \
        if curl -fsSL "https://github.com/minio/mc/releases/latest/download/mc" -o /tmp/mc 2>/dev/null; then ok=1; fi; \
    fi; \
    if [ "$ok" = "1" ] && [ -s /tmp/mc ]; then \
        install -m 0755 /tmp/mc /usr/local/bin/mc; echo "mc installed"; \
    else \
        echo "warn: skip mc (minio transfer mode unavailable, use rclone instead)"; \
    fi; \
    rm -f /tmp/mc

# docker/entrypoint.sh 使用 alpine 自带的 su-exec，Debian 上用 gosu 提供同名命令
RUN printf '#!/bin/sh\nexec gosu "$@"\n' > /usr/local/bin/su-exec \
    && chmod +x /usr/local/bin/su-exec

WORKDIR ${WORKDIR}

# 1) 安装 Python 依赖（清单来自当前 conda 环境的 pip freeze），单独成层便于缓存
#
# 注意：setuptools>=82 已经移除了 pkg_resources，而 zhconv / apscheduler / cn2an /
# pytz / ruamel.yaml / flask_restx 等运行期都要 import pkg_resources，会导致
# "ModuleNotFoundError: No module named 'pkg_resources'"。
# 这里把 pip/setuptools/wheel 固定为当前 conda 环境（nastools）里的版本，并用
# PIP_CONSTRAINT 让 pip 的“隔离构建环境”也遵守同样的 setuptools 约束。
COPY requirements.docker.txt /tmp/requirements.docker.txt
# pip 换国内源：写到 /root/.config/pip/pip.conf，容器内后续 pip 也走该源；
# PYPI_MIRROR 传空则保持官方源
RUN printf 'setuptools==81.0.0\nwheel==0.47.0\n' > /tmp/constraints.txt \
    && if [ -n "${PYPI_MIRROR}" ]; then \
         pip config set global.index-url "${PYPI_MIRROR}"; \
         pip config set global.retries 5; \
         pip config set global.timeout 60; \
       fi \
    && PIP_CONSTRAINT=/tmp/constraints.txt pip install "pip==26.2.1" \
    && PIP_CONSTRAINT=/tmp/constraints.txt pip install "setuptools==81.0.0" "wheel==0.47.0" \
    && PIP_CONSTRAINT=/tmp/constraints.txt pip install -r /tmp/requirements.docker.txt \
    && rm -rf /tmp/requirements.docker.txt

# 2) 拷贝本工程源码（排除项见 .dockerignore）
COPY . ${WORKDIR}

# 3) 沿用官方镜像的导入机制与环境准备
RUN site_packages="$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
    && echo "${WORKDIR}/" > "${site_packages}/nas-tools.pth" \
    && echo 'fs.inotify.max_user_watches=524288' >> /etc/sysctl.conf \
    && echo 'fs.inotify.max_user_instances=524288' >> /etc/sysctl.conf \
    && git config --global --add safe.directory ${WORKDIR} \
    && mkdir -p /config \
    && chmod +x ${WORKDIR}/docker/entrypoint.sh

EXPOSE 3000
VOLUME ["/config"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -fsS http://localhost:3000/ || exit 1

# 复用官方 docker/entrypoint.sh（用 bash 执行，避免 dash 下 == / &> 不兼容）
ENTRYPOINT ["/bin/bash", "/nas-tools/docker/entrypoint.sh"]
