# -*- coding: utf-8 -*-
"""集中配置读取：从同目录 ``config.json`` 读取，环境变量同名项可覆盖；缺省一律回退到安全默认值。

- ``config.json`` 不入库（见根目录 ``.gitignore``），可复制 ``config.example.json`` 后填写。
- 任何未配置的密钥 / 路径 / 地址都返回空值或安全默认值，**不会**在启动阶段抛 KeyError。
- 对应功能在检测到关键配置为空时会自行优雅降级（返回“未配置”提示或跳过该功能）。
"""

import json
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_file() -> dict:
    cfg = {}
    path = os.path.join(BASE_DIR, "config.json")
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}
    return cfg


_FILE = _load_file()


def get(key, default=None):
    """读取配置：优先级为 config.json -> 环境变量 -> 默认值。"""
    val = _FILE.get(key)
    if val is None:
        val = os.environ.get(key, default)
    return val


# ---------------- 手机（越狱 iPhone）连接 ----------------
# 手机在局域网内的地址；本机端口转发场景下可填 127.0.0.1
PHONE_IP = get("phone_ip", "127.0.0.1")
PHONE_SSH_PORT = int(get("phone_ssh_port", 22))
PHONE_SSH_USER = get("phone_ssh_user", "root")
# SSH 私钥文件路径；留空则不使用密钥认证
PHONE_SSH_KEY = get("phone_ssh_key", "")

# 电脑在局域网内的地址（供手机端脚本回填等场景使用）
PC_LAN_IP = get("pc_lan_ip", "127.0.0.1")

# ---------------- 大模型 / 视觉接口密钥（留空即禁用对应功能） ----------------
ANTDIGITALL_API_KEY = get("antdigital_api_key", "")
ZHIPU_API_KEY = get("zhipu_api_key", "")

# ---------------- 本地模型与语音素材（留空则跳过对应本地模型加载） ----------------
VOX_DIR = get("vox_dir", "")
REF_WAV = get("ref_wav", "")
REF_TEXT = get("ref_text", "")
MODELSCOPE_CACHE = get("modelscope_cache", "")
SENSEVOICE_MODEL = get("sensevoice_model", "iic/SenseVoiceSmall")

# ---------------- 可选：DSH / CodeBuddy 多 Agent CLI 集成（留空即禁用） ----------------
DOWNLOADS_DIR = get("downloads_dir", "")
DSH_CREDENTIALS_FILE = get("dsh_credentials_file", "")
NODE_EXE = get("node_exe", "")
DSH_BIN = get("dsh_bin", "")
DSH_PATCH_YML = get("dsh_patch_yml", "")
CODEBUDDY_BIN = get("codebuddy_bin", "")

# ---------------- 后端 [[READ]] / [[LS]] 工具允许访问的本机目录 ----------------
ALLOWED_ROOTS = get("allowed_roots", []) or []

# ---------------- 可选：USB 截屏辅助脚本 ----------------
PYEXE = get("python_exe", "")
PHONE_SNAP_SCRIPT = get("phone_snap_script", "")

# 豆包网页会话通道（可选；不使用可留空）
DOUBAO_BOT_ID = get("doubao_bot_id", "")
DOUBAO_MODEL_KEY = get("doubao_model_key", "")
