import os
import sys
import time
import json
import socket
import urllib.parse
import subprocess
import tempfile
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed

# ================= 配置区 =================
# Xray 核心路径
XRAY_PATH = r"D:\wall\v2rayn\v2rayN\bin\xray\xray.exe"

# 输入文件名 (默认自动去脚本同级目录下寻找)
INPUT_FILE = "ip_list.txt"

# 输出文件名 (保存在脚本同级目录下)
OUTPUT_PASS_LINKS = "delay_pass_links.txt"       # 明文导入链接 (按延迟升序)
OUTPUT_SUBSCRIBE = "delay_pass_sub.txt"          # Base64 订阅格式 (按延迟升序)
OUTPUT_REPORT = "delay_pass_report.txt"          # 详细测试报告

# 节点基础信息 (你的 Cloudflare Workers 配置)
DOMAIN = "ak.085580.xyz"
UUID = "7788b4b7-5ea1-4736-bcec-753af6c7f2c7"

# 测试参数
TEST_URL = "https://www.gstatic.com/generate_204"
TIMEOUT = 8                                       # 单个节点最大超时时间（秒）
MAX_WORKERS = 20                                  # 并发测速线程数
ONLY_STANDARD_PORTS = False                       # 设为 True 则仅测试 3478/3479 端口
# ==========================================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STANDARD_TURN_PORTS = {"3478", "3479"}


def resolve_path(filename):
    """优先按绝对路径，否则定位到脚本所在目录"""
    if os.path.isabs(filename):
        return filename
    return os.path.join(BASE_DIR, filename)


def read_lines_auto_encoding(file_path):
    """自动兼容 UTF-8 / UTF-8-BOM / GB18030(GBK) 编码读取文件"""
    for enc in ("utf-8-sig", "gb18030", "gbk"):
        try:
            with open(file_path, "r", encoding=enc) as f:
                return f.readlines()
        except UnicodeDecodeError:
            continue
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        return f.readlines()


def get_free_port():
    """获取一个本地可用的随机端口"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def wait_for_port(port, timeout=2.5):
    """轮询检测本地 Xray 端口是否已监听"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.1)
            if s.connect_ex(('127.0.0.1', port)) == 0:
                return True
        time.sleep(0.05)
    return False


def build_vless_link(ip, port, country, city):
    """生成 VLESS 分享链接，包含国家和城市备注"""
    raw_path = f"/turn://{ip}:{port}?ed=2560"
    encoded_path = urllib.parse.quote(raw_path, safe='')

    remark = f"{country}-{city}-{ip}-{port}"
    encoded_remark = urllib.parse.quote(remark)

    return (
        f"vless://{UUID}@{DOMAIN}:443?"
        f"encryption=none&security=tls&sni={DOMAIN}&"
        f"type=ws&host={DOMAIN}&path={encoded_path}#{encoded_remark}"
    )


def generate_xray_config(local_port, ip, port):
    """生成 Xray 临时配置文件"""
    raw_path = f"/turn://{ip}:{port}?ed=2560"

    return {
        "log": {"loglevel": "none"},
        "inbounds": [{
            "listen": "127.0.0.1",
            "port": local_port,
            "protocol": "http",
            "settings": {"timeout": 0}
        }],
        "outbounds": [{
            "protocol": "vless",
            "settings": {
                "vnext": [{
                    "address": DOMAIN,
                    "port": 443,
                    "users": [{"id": UUID, "encryption": "none"}]
                }]
            },
            "streamSettings": {
                "network": "ws",
                "security": "tls",
                "tlsSettings": {"serverName": DOMAIN},
                "wsSettings": {
                    "path": raw_path,
                    "headers": {"Host": DOMAIN}
                }
            }
        }]
    }


def parse_candidates(file_path):
    """解析并自动去重候选节点，准确兼容 FOFA 8列、6列与旧4列格式"""
    candidates = []
    seen = set()
    raw_count = 0

    lines = read_lines_auto_encoding(file_path)
    for line in lines:
        stripped = line.strip()
        if not stripped or 'IP地址' in stripped or '---' in stripped:
            continue

        parts = [p.strip() for p in stripped.split('|')]
        ip, port, country, city = None, None, "Unknown", "Unknown"

        # FOFA 标准 8 列导出: IP | 端口 | 国家名 | 区域 | 城市 | ASN | 组织 | 主机名
        if len(parts) >= 7:
            ip = parts[0]
            port = parts[1]
            country = parts[2] or "Unknown"
            city = (parts[4] if parts[4] else parts[3]) or "Unknown"
        # 6 列格式: 国家 | 区域 | 城市 | ASN | 组织 | IP:端口
        elif len(parts) == 6 and ':' in parts[-1]:
            host, p = parts[-1].rsplit(':', 1)
            ip = host.strip()
            port = p.strip()
            country = parts[0] or "Unknown"
            city = (parts[2] if parts[2] else parts[1]) or "Unknown"
        # 旧 4 列/5 列格式: IP | 端口 | 国家 | [区域] | 城市
        elif len(parts) >= 4:
            ip = parts[0]
            port = parts[1]
            country = parts[2] or "Unknown"
            city = (parts[4] if len(parts) >= 5 and parts[4] else parts[3]) or "Unknown"

        if not ip or not port or not port.isdigit():
            continue

        port_num = int(port)
        if not (1 <= port_num <= 65535):
            continue

        port_str = str(port_num)
        if ONLY_STANDARD_PORTS and port_str not in STANDARD_TURN_PORTS:
            continue

        raw_count += 1
        key = (ip, port_str)
        if key not in seen:
            seen.add(key)
            candidates.append((ip, port_str, country, city))

    return candidates, raw_count


def test_node(requests_mod, ip, port, country, city):
    """测试单个节点端到端连通性与真实延迟"""
    link = build_vless_link(ip, port, country, city)
    local_port = get_free_port()
    config_dict = generate_xray_config(local_port, ip, port)

    fd, temp_conf_path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(config_dict, f)

    xray_process = None
    try:
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW

        xray_process = subprocess.Popen(
            [XRAY_PATH, "run", "-c", temp_conf_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            startupinfo=startupinfo
        )

        if not wait_for_port(local_port, timeout=2.5):
            return False, "Xray_Start_Timeout", link, country, city

        proxies = {
            "http": f"http://127.0.0.1:{local_port}",
            "https": f"http://127.0.0.1:{local_port}"
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }

        start_time = time.time()
        response = requests_mod.get(TEST_URL, proxies=proxies, headers=headers, timeout=TIMEOUT)
        delay = int((time.time() - start_time) * 1000)

        if response.status_code in (200, 204):
            return True, delay, link, country, city
        return False, f"HTTP_{response.status_code}", link, country, city

    except requests_mod.exceptions.Timeout:
        return False, "Timeout", link, country, city
    except requests_mod.exceptions.RequestException:
        return False, "Connection_Error", link, country, city
    except Exception as e:
        return False, f"Error_{str(e)[:20]}", link, country, city
    finally:
        if xray_process:
            xray_process.kill()
            xray_process.wait()
        try:
            os.remove(temp_conf_path)
        except OSError:
            pass


def main():
    try:
        import requests
    except ImportError:
        print("[错误] 当前 Python 环境未安装 requests 库！")
        print("请打开命令提示符执行: pip install requests")
        return

    if not os.path.exists(XRAY_PATH):
        print(f"[错误] 找不到 xray.exe，请检查路径是否正确：\n{XRAY_PATH}")
        return

    input_path = resolve_path(INPUT_FILE)
    if not os.path.exists(input_path):
        # 兼容 Windows 隐藏扩展名导致的 ip_list.txt.txt
        alt_path = input_path + ".txt"
        if os.path.exists(alt_path):
            input_path = alt_path
        else:
            print(f"[错误] 找不到输入文件：\n{input_path}")
            return

    candidates, raw_count = parse_candidates(input_path)
    if not candidates:
        print("[警告] 没有在输入文件中解析到有效的节点数据！请检查 txt 格式。")
        return

    print(f"[*] 读取文件: {input_path}")
    print(f"[*] 原始有效行: {raw_count} | 去重后待测节点: {len(candidates)} 个 (并发: {MAX_WORKERS})")

    pass_results = []
    fail_reports = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_node = {
            executor.submit(test_node, requests, ip, port, country, city): (ip, port, country, city)
            for ip, port, country, city in candidates
        }

        for future in as_completed(future_to_node):
            ip, port, country, city = future_to_node[future]
            success, result, link, _, _ = future.result()

            if success:
                print(f"[通过] {country}-{city} | {ip}:{port} | 延迟: {result}ms")
                report_line = f"PASS  | {ip}:{port:<5} | {country}-{city} | Delay: {result}ms"
                pass_results.append((result, link, report_line))
            else:
                print(f"[失败] {country}-{city} | {ip}:{port} | 原因: {result}")
                fail_reports.append(f"FAIL  | {ip}:{port:<5} | {country}-{city} | Reason: {result}")

    pass_results.sort(key=lambda x: x[0])

    pass_links = [item[1] for item in pass_results]
    pass_reports = [item[2] for item in pass_results]

    out_links_path = resolve_path(OUTPUT_PASS_LINKS)
    out_sub_path = resolve_path(OUTPUT_SUBSCRIBE)
    out_report_path = resolve_path(OUTPUT_REPORT)

    raw_links_str = "\n".join(pass_links)
    with open(out_links_path, 'w', encoding='utf-8') as f:
        f.write(raw_links_str)

    if pass_links:
        b64_links = base64.b64encode(raw_links_str.encode('utf-8')).decode('utf-8')
        with open(out_sub_path, 'w', encoding='utf-8') as f:
            f.write(b64_links)

    with open(out_report_path, 'w', encoding='utf-8') as f:
        f.write("\n".join(pass_reports + fail_reports))

    print(f"\n[*] ================= 测试完成 =================")
    print(f"[*] 去重后总数: {len(candidates)} | 可用节点: {len(pass_links)}")
    if pass_results:
        print(f"[*] 最快节点延迟: {pass_results[0][0]}ms | 最慢可用延迟: {pass_results[-1][0]}ms")
    print(f"[*] 明文链接已保存至: {out_links_path}")
    if pass_links:
        print(f"[*] 订阅文件已保存至: {out_sub_path}")
    print(f"[*] 详细测试报告已存: {out_report_path}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("\n[程序发生未预期异常]：")
        traceback.print_exc()
    finally:
        try:
            input("\n运行结束，按回车键退出...")
        except EOFError:
            pass
