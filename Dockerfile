FROM python:3.11-slim

WORKDIR /app

# 复制依赖文件
COPY requirements.txt .

# 安装依赖
RUN pip install --no-cache-dir -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 复制应用代码
COPY . .

# 暴露端口（与 env.ini [server] port / docker-compose 映射一致）
EXPOSE 8001

# 启动命令
CMD ["python", "main.py"]
