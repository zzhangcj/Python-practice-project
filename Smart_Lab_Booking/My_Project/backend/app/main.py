import asyncio
from contextlib import asynccontextmanager
from app.models.user import User
from app.models.equipment import Equipment
from app.database import Base, engine
from app.models.lab import Lab
from app.models.reservation import Reservation
from app.api import api
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from app.config import UPLOAD_DIR
from fastapi.exceptions import RequestValidationError
from starlette.middleware.cors import CORSMiddleware
from app.services import kb_service, reservation_service
from app.common.exceptions import (
    BusinessException,
    business_exception_handler,
    http_exception_handler,
    validation_exception_handler,
    global_exception_handler,
)
import logging

# 以当前模块名作为日志名
logger = logging.getLogger(__name__)

Base.metadata.create_all(bind=engine)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 预热向量库：模型加载（约 15s）挪到启动阶段，避免拖慢首个请求、触发前端超时
    try:
        await asyncio.to_thread(kb_service.warmup)  # to_thread：别阻塞事件循环
    except Exception:
        logger.exception("向量库预热失败，服务继续启动")
    # 启动项目开启异步的扫描任务
    task = asyncio.create_task(reservation_service.run_expire_scan())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(
            task, return_exceptions=True
        )  # 取消后台任务不要把cancel的error再抛回给lifespan


app = FastAPI(
    lifespan=lifespan,
    # 开启docs页面
    docs_url="/docs",
    # 替换成国内可访问的CDN地址
    swagger_ui_parameters={
        "swaggerJsUrl": "https://cdn.bootcdn.net/ajax/libs/swagger-ui/5.17.12/swagger-ui-bundle.js",
        "swaggerCssUrl": "https://cdn.bootcdn.net/ajax/libs/swagger-ui/5.17.12/swagger-ui.css",
    },
)


origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,  # 允许的前端源，不要直接写 ["*"]
    allow_credentials=True,  # ✅ 关键：允许前端携带 Authorization token
    allow_methods=["*"],  # 允许所有请求方法 GET POST PUT DELETE OPTIONS
    allow_headers=["*"],  # 允许所有请求头（包含Authorization）
)

app.include_router(api)


# 注册异常处理器
app.add_exception_handler(BusinessException, business_exception_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
# 全局的异常兜底，必须放在最后注册！！
app.add_exception_handler(Exception, global_exception_handler)


# 挂载静态资源：/uploads/xxx.jpg → uploads/xxx.jpg
app.mount("/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")


@app.get("/")
def root():
    return {"message": "Hello FastAPI"}
