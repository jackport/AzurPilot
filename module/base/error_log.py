"""保存错误现场：最近截图、日志文件、LLM 错误分析与过期现场清理。"""

import os
import pathlib
import re
import sys
import time
from datetime import datetime


def log_source_watermark(logger, cached=False):
    """来源标记始终启用；导入或线程启动失败均不影响原流程。"""
    try:
        from module.base.log_watermark import start_log_watermark
        start_log_watermark(cached=cached)
    except Exception:
        logger.debug('[来源水印] 无法启动，已跳过')


def cleanup_error_logs(config, config_name, folder_path, logger):
    """按过期天数清理错误现场目录。

    过期条目按「错误日志 - 过期错误日志处理方式」归置：直接删除、
    拷贝备份（``bak/<时间戳>/``）或压缩备份
    （``bak/<日期范围>_<实例名>.<压缩后缀>``，格式由「压缩格式」决定）。
    ``bak`` 目录不参与扫描，不会被重复处理。清理是尽力而为的：
    单个条目失败只记警告，不让清理本身的异常盖掉正在处理的错误。

    Args:
        config: 当前运行实例的配置对象。
        config_name (str): 配置实例名称。
        folder_path (str): 错误日志根目录，即 ``./log/error/<实例名>``。
        logger: 当前运行实例使用的日志对象。

    Returns:
        int: 处理的现场目录数量。
    """
    from module.base import archive

    days = archive.read_days(config, 'Error_SaveErrorRetentionDays', default=0)
    if days <= 0 or not os.path.isdir(folder_path):
        return 0

    now = time.time()
    deadline = days * 86400
    expired = []
    try:
        names = os.listdir(folder_path)
    except OSError as e:
        logger.warning(f'[AzurPilot] 读取错误日志目录失败 {folder_path}: {e}，本次跳过清理')
        return 0
    for name in names:
        if name == 'bak':
            continue
        folder = os.path.join(folder_path, name)
        if not os.path.isdir(folder):
            continue
        try:
            older = now - os.path.getmtime(folder) >= deadline
        except OSError:
            continue
        if older:
            expired.append(folder)

    if not expired:
        return 0

    method = archive.read_method(
        config, 'Error_SaveErrorBackUpMethod', default='zip')
    zip_method = archive.read_zip_method(
        config, 'Error_SaveErrorZipMethod', default='zip')
    handled = archive.expire(
        expired, os.path.join(folder_path, 'bak'), method, zip_method,
        config_name)

    if handled:
        logger.info(
            f'[AzurPilot] 已处理 {handled} 个超过 {days} 天的错误日志'
            f'（{method}），备份目录 log/error/{config_name}/bak')
    return handled


def save_error_log(config, config_name=None, device=None, *, logger, source_watermark=None, cleanup=None):
    """保存错误现场：最近截图和日志文件到 ./log/error/<config-name>/<timestamp>/。

    同时触发 LLM 错误分析（如果启用）。

    Args:
        config: 当前运行实例的配置对象。
        config_name (str, optional): 配置实例名称，默认读取 ``config.config_name``。
        device (Device, optional): 已初始化的设备；未提供时不保存截图。
        logger: 当前运行实例使用的日志对象。
        source_watermark (Callable, optional): 写入来源标记的实现。
        cleanup (Callable, optional): 清理过期现场的实现。
    """
    from module.base.utils import save_image
    from module.handler.sensitive_info import (handle_sensitive_image,
                                               handle_sensitive_logs)

    if config_name is None:
        config_name = getattr(config, 'config_name', 'alas')
    initial_log_file = getattr(logger, 'log_file', None)
    # LLM 错误分析放在最前面，避免后续截图保存时二次崩溃导致分析未执行
    try:
        if config is not None and getattr(config, 'Error_LlmAnalysis', False):
            from module.llm import analyze_exception
            _, exc_value, _ = sys.exc_info()
            if exc_value is not None:
                analyze_exception(config, exc_value)
    except Exception as e:
        logger.exception_context(
            title='LLM 错误分析失败',
            exc=e,
            impact='不影响任务恢复，但本次错误不会生成 LLM 分析结果。',
            action='检查 LLM API 配置、网络和配额；直接根据错误现场排查。',
            level=30,
        )

    if getattr(config, 'Error_SaveError', False):
        config_folder = pathlib.Path(f"./log/error/{config_name}")
        folder = config_folder.joinpath(str(int(time.time() * 1000)))
        folder.mkdir(parents=True, exist_ok=True)
        if source_watermark is None:
            log_source_watermark(logger, cached=True)
        else:
            source_watermark(cached=True)
        logger.warning(f'[AzurPilot] 保存错误日志: {folder}')

        try:
            # 只在已经初始化了设备时才尝试保存截图，避免按需初始化时二次崩溃
            if device is not None:
                for data in device.screenshot_deque:
                    image_time = datetime.strftime(data['time'], '%Y-%m-%d_%H-%M-%S-%f')
                    image = handle_sensitive_image(data['image'])
                    save_image(image, f'{folder}/{image_time}.png')
        except Exception as e:
            logger.error(f"[AzurPilot] 保存错误截图失败: {e}")

        try:
            active_log_file = logger.log_file
            with open(active_log_file, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            if initial_log_file and initial_log_file != active_log_file:
                # 保存期间轮转时，触发归档的异常可能仍在前一个文件。
                try:
                    with open(initial_log_file, 'r', encoding='utf-8') as f:
                        lines = f.readlines() + lines
                except (OSError, UnicodeError) as e:
                    logger.warning(f'[AzurPilot] 无法读取轮转前的日志，继续保存当前日志: {e}')
            start = 0
            for index, line in enumerate(lines):
                line = line.strip(' \r\t\n')
                if re.match('^═{15,}$', line):
                    start = max(0, index - 2)
            lines = handle_sensitive_logs(lines[start:])
            with open(f'{folder}/log.txt', 'w', encoding='utf-8') as f:
                f.writelines(lines)
        except Exception as e:
            logger.error(f"[AzurPilot] 保存错误日志失败: {e}")

        if cleanup is None:
            cleanup_error_logs(config, config_name, config_folder, logger)
        else:
            cleanup(config_folder)
