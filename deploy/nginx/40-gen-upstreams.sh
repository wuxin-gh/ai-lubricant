#!/bin/sh
# 生成 upstream 的 server 列表：把逗号分隔的 *_HOSTS（或单个 *_HOST）展开成
# nginx 的 server 指令，写进 /etc/nginx/upstreams/*.conf，供模板 include。
#
# nginx 官方镜像的 entrypoint 会按文件名顺序执行 /docker-entrypoint.d/*.sh，
# 且 20-envsubst-on-templates.sh 在本脚本之前已把模板渲染成 conf.d/default.conf
# （include 的是 /etc/nginx/upstreams/*，此时还没生成也没关系——nginx -t 在最后）。
#
# 环境变量：
#   MAIN_HOST / MAIN_HOSTS              数据面地址（MAIN_HOSTS 逗号优先）
#   LLM_GATEWAY_HOST / LLM_GATEWAY_HOSTS
#   LLM_CONTROL_HOST / LLM_CONTROL_HOSTS    LLM 控制面（供应商管理域）
#   MCP_RUNTIME_HOST / MCP_RUNTIME_HOSTS
set -eu

OUT_DIR=/etc/nginx/upstreams
mkdir -p "$OUT_DIR"

# gen <outname> <single_env_value>
gen() {
    out="$OUT_DIR/$1.conf"
    val="$2"
    : > "$out"
    if [ -z "$val" ]; then
        # 没配置就别写空 upstream（nginx 会报错）；写一个占位并提示
        echo "# WARNING: upstream $1 未配置地址" > "$out"
        return
    fi
    # 逗号 → 逐个地址一行 server
    old_ifs="$IFS"
    IFS=','
    for addr in $val; do
        addr=$(echo "$addr" | tr -d '[:space:]')
        # resolve：配合 resolver 周期性重解析域名，后端容器重建换 IP 不再 502
        [ -n "$addr" ] && echo "    server $addr resolve;" >> "$out"
    done
    IFS="$old_ifs"
}

# 优先用 *_HOSTS（多副本逗号列表），否则回退单个 *_HOST
gen main    "${MAIN_HOSTS:-${MAIN_HOST:-}}"
gen gateway "${LLM_GATEWAY_HOSTS:-${LLM_GATEWAY_HOST:-}}"
gen control "${LLM_CONTROL_HOSTS:-${LLM_CONTROL_HOST:-}}"
gen mcp     "${MCP_RUNTIME_HOSTS:-${MCP_RUNTIME_HOST:-}}"

echo "[gen-upstreams] main=$(tr -d '\n' < "$OUT_DIR/main.conf" 2>/dev/null | sed 's/^ *//')"
echo "[gen-upstreams] gateway=$(tr -d '\n' < "$OUT_DIR/gateway.conf" 2>/dev/null | sed 's/^ *//')"
echo "[gen-upstreams] control=$(tr -d '\n' < "$OUT_DIR/control.conf" 2>/dev/null | sed 's/^ *//')"
echo "[gen-upstreams] mcp=$(tr -d '\n' < "$OUT_DIR/mcp.conf" 2>/dev/null | sed 's/^ *//')"