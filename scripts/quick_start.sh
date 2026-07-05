#!/bin/bash
# ══════════════════════════════════════════════════════
# AlphaSentinel 快速启动脚本
# ══════════════════════════════════════════════════════
set -e

BOLD='\033[1m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

echo -e "${BOLD}"
echo "  ╔═══════════════════════════════════════╗"
echo "  ║   AlphaSentinel 阿尔法哨兵            ║"
echo "  ║   智能加密货币辅助交易系统 V3.0        ║"
echo "  ╚═══════════════════════════════════════╝"
echo -e "${NC}"

# 1. 检查.env文件
if [ ! -f ".env" ]; then
    echo -e "${YELLOW}⚠️  未找到 .env 文件，正在从模板创建...${NC}"
    cp .env.example .env
    echo -e "${RED}❗ 请编辑 .env 文件，填写以下必要配置：${NC}"
    echo "   - ANTHROPIC_API_KEY 或 DEEPSEEK_API_KEY（LLM分析必须至少一个）"
    echo "   - DINGTALK_WEBHOOK（钉钉推送，强烈建议配置）"
    echo "   - WECHAT_WEBHOOK（企业微信推送，可选）"
    echo ""
    echo "配置完成后，重新运行此脚本"
    exit 1
fi

# 2. 检查Docker
if ! command -v docker &> /dev/null; then
    echo -e "${RED}❌ 未安装Docker，请先安装：https://docs.docker.com/get-docker/${NC}"
    exit 1
fi

if ! command -v docker-compose &> /dev/null && ! docker compose version &> /dev/null; then
    echo -e "${RED}❌ 未安装Docker Compose${NC}"
    exit 1
fi

echo -e "${GREEN}✅ 环境检查通过${NC}"
echo ""

# 3. 创建必要目录
mkdir -p logs

# 4. 启动基础服务
echo -e "${BOLD}🚀 启动数据库和缓存服务...${NC}"
docker compose up -d postgres redis

echo "等待数据库就绪..."
sleep 5

# 5. 等待PostgreSQL就绪
for i in {1..30}; do
    if docker compose exec postgres pg_isready -U alpha -d alphasentinel &>/dev/null; then
        echo -e "${GREEN}✅ PostgreSQL 就绪${NC}"
        break
    fi
    echo "等待PostgreSQL... ($i/30)"
    sleep 2
done

# 6. 启动应用
echo -e "${BOLD}🚀 启动主应用...${NC}"
docker compose up -d api scheduler

echo ""
echo -e "${GREEN}╔═════════════════════════════════════════╗${NC}"
echo -e "${GREEN}║   ✅ AlphaSentinel 启动成功！           ║${NC}"
echo -e "${GREEN}╠═════════════════════════════════════════╣${NC}"
echo -e "${GREEN}║   Web API: http://localhost:8000         ║${NC}"
echo -e "${GREEN}║   API文档: http://localhost:8000/docs    ║${NC}"
echo -e "${GREEN}║   健康检查: http://localhost:8000/health ║${NC}"
echo -e "${GREEN}╚═════════════════════════════════════════╝${NC}"
echo ""
echo -e "${YELLOW}📋 常用命令：${NC}"
echo "  查看日志:     docker compose logs -f scheduler"
echo "  查看API日志:  docker compose logs -f api"
echo "  停止服务:     docker compose down"
echo "  重启服务:     docker compose restart"
echo ""
echo -e "${YELLOW}🧪 发送测试推送：${NC}"
echo "  curl -X POST http://localhost:8000/api/push/test?channel=dingtalk"
