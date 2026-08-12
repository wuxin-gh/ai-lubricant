import asyncio
import re
import json
import traceback
import sys
from pathlib import Path
import aiohttp
from loguru import logger
from aliyunsdkcore.client import AcsClient
from aliyunsdkalidns.request.v20150109 import DescribeDomainRecordsRequest, UpdateDomainRecordRequest, \
    AddDomainRecordRequest
import aiofiles
from constant import ROOT_FOLDER
from notice import NoticeUtil

# from util import notify

# --- 常量定义 ---
IPV4_REG = r'((25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])\.){3,3}(25[0-5]|(2[0-4]|1{0,1}[0-9]){0,1}[0-9])'
IPV6_REG = r'(([0-9a-fA-F]{1,4}:){7,7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|[0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|:((:[0-9a-fA-F]{1,4}){1,7}|:))'

CONFIG_PATH = ROOT_FOLDER / 'config' / 'ddns.json'


async def load_config():
    """实时读取配置文件"""
    if CONFIG_PATH.exists() is False:
        logger.error(f"未找到配置文件: {CONFIG_PATH}")
        sys.exit(1)
    try:
        async with aiofiles.open(CONFIG_PATH) as f:
            return json.loads(await f.read())
    except Exception as e:
        logger.error(f"读取配置失败: {e}")
        return {}


class IPGetter:
    """使用 aiohttp 异步获取 IP 地址"""

    @staticmethod
    async def fetch_ip(session, url, reg):
        try:
            async with session.get(url, timeout=10) as response:
                text = await response.text()
                match = re.search(reg, text)
                if match:
                    return match.group(0)
        except:
            pass
        return None

    @classmethod
    async def get_best_ip(cls, urls, reg, proxy=None):
        # 忽略 SSL 验证（部分接口证书可能过期）
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(connector=connector, proxy=proxy) as session:
            tasks = [cls.fetch_ip(session, url, reg) for url in urls]
            results = await asyncio.gather(*tasks)
            valid_ips = [ip for ip in results if ip]
            if not valid_ips:
                return None
            # 返回众数 IP
            return max(set(valid_ips), key=valid_ips.count)


class CloudflareProvider:
    def __init__(self, conf):
        self.conf = conf
        self.base_url = "https://api.cloudflare.com/client/v4"
        self.headers = {
            "Authorization": f"Bearer {conf.get('api_token')}",
            "Content-Type": "application/json"
        }

    async def _request(self, session: aiohttp.ClientSession, method, path, **kwargs):
        async with session.request(method, f"{self.base_url}{path}", headers=self.headers, **kwargs) as resp:
            data = await resp.json()
            if not data.get("success"):
                raise Exception(f"CF API Error: {data.get('errors')}")
            return data

    async def sync(self, ipv4, ipv6):
        if not self.conf.get("enable"): return
        logger.debug("Cloudflare: 开始检查记录...")

        async with aiohttp.ClientSession() as session:
            try:
                # 1. 获取 Zone ID
                zones = await self._request(session, "GET", "/zones", params={"name": self.conf["domain"]})
                zone_id = zones["result"][0]["id"]

                # 2. 获取现有的 DNS 记录
                dns_res = await self._request(session, "GET", f"/zones/{zone_id}/dns_records")
                existing = {(r["name"], r["type"]): r for r in dns_res["result"]}

                # 3. 遍历需要管理的子域名
                for sub in self.conf.get("names", []):
                    full_name = f"{sub}.{self.conf['domain']}" if sub != "@" else self.conf["domain"]

                    for ip_type, current_ip in [("A", ipv4), ("AAAA", ipv6)]:
                        if not current_ip: continue

                        key = (full_name, ip_type)
                        payload = {
                            "type": ip_type,
                            "name": full_name,
                            "content": current_ip,
                            "comment": self.conf.get("comment", "ddns"),
                            "proxied": self.conf.get("proxied", False)
                        }

                        if key in existing:
                            record = existing[key]
                            if record["content"] != current_ip:
                                await self._request(session, "PUT", f"/zones/{zone_id}/dns_records/{record['id']}",
                                                    json=payload)
                                await NoticeUtil.send_title_notice(
                                    'DDNS通知', f"CF: 更新 {full_name} ({ip_type}) -> {current_ip}", "wechat1")
                                logger.debug(f"CF: 更新 {full_name} ({ip_type}) -> {current_ip}", "wechat1")
                        else:
                            await self._request(session, "POST", f"/zones/{zone_id}/dns_records", json=payload)
                            logger.debug(f"CF: 新增 {full_name} ({ip_type}) -> {current_ip}")
                            await NoticeUtil.send_title_notice(
                                'DDNS通知', f"CF: 新增 {full_name} ({ip_type}) -> {current_ip}", "wechat1")
            except Exception as e:
                logger.error(f"Cloudflare 同步失败: {e}")
                await NoticeUtil.send_title_notice('DDNS通知', f"Cloudflare DDNS 更新 异常， {str(e)}")


class AliyunProvider:
    def __init__(self, conf):
        self.conf = conf
        self.client = AcsClient(conf.get('access_key_id'), conf.get('access_key_secret'),
                                conf.get('region_id', 'cn-hangzhou'))

    def _do_request(self, request):
        return json.loads(self.client.do_action_with_exception(request))

    async def sync(self, ipv4, ipv6):
        if not self.conf.get("enable"):
            return
        logger.debug("Aliyun: 开始检查记录...")

        loop = asyncio.get_event_loop()

        try:
            # 1. 获取现有记录 (阿里云 SDK 是同步的，需放进线程池)
            req = DescribeDomainRecordsRequest.DescribeDomainRecordsRequest()
            req.set_DomainName(self.conf["domain"])
            req.set_PageSize(500)
            res = await loop.run_in_executor(None, self._do_request, req)

            existing = {(r["RR"], r["Type"]): r for r in res["DomainRecords"]["Record"]}

            # 2. 遍历同步
            for sub in self.conf.get("names", []):
                for ip_type, current_ip in [("A", ipv4), ("AAAA", ipv6)]:
                    # if self.conf.get('is_ipv6', False) is False and current_ip == ipv6:
                    #     continue
                    if not current_ip: continue
                    key = (sub, ip_type)

                    if key in existing:
                        record = existing[key]
                        if record["Value"] != current_ip:
                            u_req = UpdateDomainRecordRequest.UpdateDomainRecordRequest()
                            u_req.set_RecordId(record["RecordId"])
                            u_req.set_RR(sub)
                            u_req.set_Type(ip_type)
                            u_req.set_Value(current_ip)
                            await loop.run_in_executor(None, self._do_request, u_req)
                            logger.debug(f"Aliyun: 更新 {sub} ({ip_type}) -> {current_ip}")
                            await NoticeUtil.send_title_notice(
                                'DDNS通知', f"Aliyun: 更新 {sub} ({ip_type}) -> {current_ip}", "wechat1")
                    else:
                        a_req = AddDomainRecordRequest.AddDomainRecordRequest()
                        a_req.set_DomainName(self.conf["domain"])
                        a_req.set_RR(sub)
                        a_req.set_Type(ip_type)
                        a_req.set_Value(current_ip)
                        await loop.run_in_executor(None, self._do_request, a_req)
                        logger.debug(f"Aliyun: 新增 {sub} ({ip_type}) -> {current_ip}")
                        await NoticeUtil.send_title_notice(
                            'DDNS通知', f"Aliyun: 新增 {sub} ({ip_type}) -> {current_ip}", "wechat1")
        except Exception as e:
            logger.error(f"Aliyun 同步失败: {e}")
            await NoticeUtil.send_title_notice('DDNS通知', f"Aliyun DDNS 更新 异常， {str(e)}")


async def main():
    # 每次运行重新加载配置
    config = await load_config()

    # 1. 异步获取公网 IP
    logger.debug("正在获取公网 IP 地址...")
    ipv4_task = IPGetter.get_best_ip(config.get("ipv4_list", []), IPV4_REG)
    ipv6_task = IPGetter.get_best_ip(config.get("ipv6_list", []), IPV6_REG)

    ipv4, ipv6 = await asyncio.gather(ipv4_task, ipv6_task)
    logger.debug(f"检测结果: IPv4={ipv4}, IPv6={ipv6}")

    if not ipv4 and not ipv6:
        logger.debug("未能获取到任何有效 IP，跳过本次更新。")
        return

    tasks = []
    for i in config['data']:
        if i.get('enable'):
            proxy = i.get('proxy')
            if proxy is not None:
                ipv4_task = IPGetter.get_best_ip(config.get("ipv4_list", []), IPV4_REG, proxy=proxy)
                ipv6_task = IPGetter.get_best_ip(config.get("ipv6_list", []), IPV6_REG, proxy=proxy)
                ipv4, ipv6 = await asyncio.gather(ipv4_task, ipv6_task)
            if i['type'] == 'aliyun':
                tasks.append(AliyunProvider(i).sync(ipv4, ipv6))
            elif i['type'] == 'cloudflare':
                tasks.append(CloudflareProvider(i).sync(ipv4, ipv6))

    if tasks:
        await asyncio.gather(*tasks)
    logger.debug("DDNS 任务处理完成。")


async def timing():
    while True:
        try:
            logger.debug("开始执行 DDNS 任务...")
            await main()
        except:
            await NoticeUtil.send_title_notice("DDNS通知", f"执行异常: {traceback.format_exc()}")
        await asyncio.sleep(2 * 60)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception:
        logger.error(traceback.format_exc())
