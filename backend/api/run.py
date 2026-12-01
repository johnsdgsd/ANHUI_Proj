import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask
from backend.api.business_api import inventory_opti_bp, global_optimization_bp, transfer_bp, emergency_bp, substation_replenish_bp, substation_stock_limit_bp, warehouse_layout_bp
from backend.Scheduling import aps_scheduling_bp
from backend.config.config import API_CONFIG
from backend.api.license_guard import validate_license_or_exit, start_daily_check

app = Flask(__name__)

# 注册所有蓝图
app.register_blueprint(inventory_opti_bp)
app.register_blueprint(aps_scheduling_bp)
app.register_blueprint(global_optimization_bp)
app.register_blueprint(transfer_bp)
app.register_blueprint(emergency_bp)
app.register_blueprint(substation_replenish_bp)
app.register_blueprint(substation_stock_limit_bp)
app.register_blueprint(warehouse_layout_bp)
# 健康检查路由
@app.route('/health', methods=['GET'])
def health():
    return {"status": "ok"}

host = API_CONFIG['server']['host']
port = API_CONFIG['server']['port']
if __name__ == '__main__':
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
    )
    print("环境变量配置:")
    print(f"  DB_HOST: {API_CONFIG['database']['host']}")
    print(f"  DB_PORT: {API_CONFIG['database']['port']}")
    print(f"  SERVER_HOST: {API_CONFIG['server']['host']}")
    print(f"  SERVER_PORT: {API_CONFIG['server']['port']}")

    # 启动级 License 校验：任何一步失败都会打印日志并直接退出进程。
    validate_license_or_exit("startup")
    start_daily_check()

    debug = str(os.environ.get("FLASK_DEBUG", "0")).strip().lower() in (
        "1", "true", "yes", "on")
    app.run(host=host, port=port, debug=debug, use_reloader=False)
