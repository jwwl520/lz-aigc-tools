"""
无字幕视频基础检查（命名规范、编号重复、序列完整性、分辨率）
用法：
    python video_checker.py <文件夹路径>
    或 import video_checker; video_checker.check_folder("路径")
"""

import json as _json
import os
import re
import subprocess
import sys

VIDEO_EXTENSIONS = ('.mp4', '.avi', '.mkv', '.mov', '.flv', '.wmv', '.m4v', '.rmvb')

# 合规分辨率（宽×高，竖屏 9:16）
VALID_RESOLUTIONS = {(1080, 1920)}
# 要求编码（hevc / h265）
VALID_CODECS = {"hevc", "h265"}
# 最低码率 kbps
MIN_BITRATE_KBPS = 10000
# 最低帧率 fps
MIN_FPS = 30


def _load_video_files(folder: str) -> list[dict]:
    """扫描文件夹，返回视频文件数据列表"""
    files = []
    for name in os.listdir(folder):
        if name.lower().endswith(VIDEO_EXTENSIONS):
            path = os.path.join(folder, name)
            base_name = os.path.splitext(name)[0]
            files.append({
                'name': name,
                'path': path,
                'base_name': base_name,
                'status': '待检查',
                'problems': [],
            })
    files.sort(key=lambda x: x['name'])
    return files


def check_naming_and_sequence(video_data: list[dict], log=print) -> list[str]:
    """
    检查命名规范 + 编号重复 + 序列完整性。

    参数：
        video_data: _load_video_files() 返回的列表，函数会原地修改 status/problems 字段
        log: 日志函数，默认 print

    返回：
        问题描述字符串列表，无问题时为空列表
    """
    problems = []
    ep_numbers = {}   # {ep_num: [filename, ...]}
    invalid_count = 0
    duplicate_count = 0

    log(f"  开始检查 {len(video_data)} 个视频文件的命名规范...")

    for video in video_data:
        base_name = video['base_name']
        # 严格要求大写 EP + 纯数字
        match = re.match(r'^EP(\d+)$', base_name)

        if not match:
            invalid_count += 1
            video['status'] = '✗ 命名错误'
            video['problems'].append('文件名必须是 EP+数字 格式（EP必须大写，如 EP1、EP2）')
            problems.append(f"{video['name']}: 命名不规范")

            if re.match(r'^ep\d+$', base_name):
                log(f"  ✗ {video['name']}: EP 必须大写（当前为小写 ep）")
            elif re.match(r'^EP\d+.+', base_name):
                log(f"  ✗ {video['name']}: EP 数字后不能有其他字符（如括号、下划线等）")
            elif 'EP' in base_name.upper():
                log(f"  ✗ {video['name']}: EP 和数字之间不能有空格或其他字符")
            else:
                log(f"  ✗ {video['name']}: 文件名不符合 EP+数字 格式")
        else:
            ep_num = int(match.group(1))

            if ep_num in ep_numbers:
                duplicate_count += 1
                ep_numbers[ep_num].append(video['name'])
                video['status'] = '✗ 重复编号'
                video['problems'].append(f'EP{ep_num} 编号重复')
                problems.append(f"{video['name']}: EP{ep_num} 重复")
                log(f"  ✗ {video['name']}: EP{ep_num} 编号重复")
            else:
                ep_numbers[ep_num] = [video['name']]
                if video['status'] == '待检查':
                    video['status'] = '✓ 通过'
                log(f"  ✓ {video['name']}: 命名正确 (EP{ep_num})")

    # 序列完整性
    if ep_numbers:
        min_ep = min(ep_numbers.keys())
        max_ep = max(ep_numbers.keys())
        missing = sorted(set(range(min_ep, max_ep + 1)) - set(ep_numbers.keys()))
        if missing:
            msg = f"缺少集数: EP{', EP'.join(map(str, missing))}"
            problems.append(msg)
            log(f"\n  ⚠️ {msg}")

    # 汇总
    valid_count = len(video_data) - invalid_count - duplicate_count
    log(f"\n  命名检查结果:")
    log(f"    ✓ 命名正确: {valid_count} 个")
    if invalid_count > 0:
        log(f"    ✗ 命名错误: {invalid_count} 个")
    if duplicate_count > 0:
        log(f"    ✗ 编号重复: {duplicate_count} 个")
    if not problems:
        log("  ✓ 所有视频文件命名规范检查通过")

    return problems


def _get_video_info(video_path: str) -> dict | None:
    """
    使用 ffprobe 一次性获取宽高、编码格式、码率、帧率。
    返回 {width, height, codec, bitrate_kbps, fps}；失败返回 None。
    """
    try:
        result = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-print_format', 'json',
             '-show_streams', '-show_format', '-select_streams', 'v:0', video_path],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30
        )
        if result.returncode != 0:
            print(f"  [ffprobe] 返回非零退出码 {result.returncode}，stderr: {result.stderr[:200]}")
            return None
        if not result.stdout.strip():
            print(f"  [ffprobe] 输出为空，文件可能损坏或路径含特殊字符: {video_path}")
            return None
        data = _json.loads(result.stdout)
        streams = data.get('streams', [])
        if not streams:
            print(f"  [ffprobe] 未找到视频流: {video_path}")
            return None
        stream = streams[0]
        width  = int(stream['width'])
        height = int(stream['height'])
        codec  = stream.get('codec_name', '').lower()
        # 码率优先取视频流，其次取容器整体
        raw_br = stream.get('bit_rate') or data.get('format', {}).get('bit_rate')
        bitrate_kbps = int(raw_br) // 1000 if raw_br else None
        # 帧率：r_frame_rate 是精确值（如 "30/1" 或 "60000/1001"）
        fps: float | None = None
        raw_fps = stream.get('r_frame_rate') or stream.get('avg_frame_rate')
        if raw_fps and '/' in raw_fps:
            num, den = raw_fps.split('/')
            fps = round(int(num) / int(den), 3) if int(den) != 0 else None
        return {'width': width, 'height': height, 'codec': codec, 'bitrate_kbps': bitrate_kbps, 'fps': fps}
    except FileNotFoundError:
        print("  [ffprobe] 未找到 ffprobe 命令，请确认 ffmpeg 已安装并加入 PATH")
        return None
    except Exception as e:
        print(f"  [ffprobe] 解析异常: {type(e).__name__}: {e}")
        return None


def check_format(video_data: list[dict], log=print) -> list[str]:
    """检查视频格式，所有文件必须是 .mp4"""
    problems = []
    log(f"  开始检查 {len(video_data)} 个视频文件的格式...")
    for video in video_data:
        if not video['name'].lower().endswith('.mp4'):
            ext = os.path.splitext(video['name'])[1] or '（无后缀）'
            video['status'] = '✗ 格式错误'
            video['problems'].append(f'文件格式必须是 .mp4，当前为 {ext}')
            problems.append(f"{video['name']}: 格式不是 .mp4（{ext}）")
            log(f"  ✗ {video['name']}: 格式不是 .mp4")
        else:
            log(f"  ✓ {video['name']}: 格式正确")
    if not problems:
        log("  ✓ 所有视频格式检查通过")
    return problems


def check_resolution(video_data: list[dict], log=print) -> list[str]:
    """
    检查视频分辨率、编码格式、码率、帧率。
    规则：分辨率 1080×1920，编码 HEVC，码率 >= 10000 kbps，帧率 >= 30 fps。
    """
    problems = []
    log(f"  开始检查 {len(video_data)} 个视频的分辨率/编码/码率/帧率...")
    for video in video_data:
        info = _get_video_info(video['path'])
        if info is None:
            video['problems'].append('无法读取视频信息（ffprobe 失败）')
            problems.append(f"{video['name']}: 无法读取视频信息")
            log(f"  ⚠️ {video['name']}: 无法读取视频信息")
            continue

        w, h  = info['width'], info['height']
        codec = info['codec']
        br    = info['bitrate_kbps']
        fps   = info['fps']
        errs  = []

        # 分辨率
        if (w, h) not in VALID_RESOLUTIONS:
            errs.append(f'分辨率 {w}×{h}（需为 1080×1920）')
        # 编码
        if codec not in VALID_CODECS:
            errs.append(f'编码格式 {codec.upper() or "未知"}（需为 HEVC）')
        # 码率
        if br is None:
            errs.append('无法读取码率')
        elif br < MIN_BITRATE_KBPS:
            errs.append(f'码率 {br} kbps 不足 {MIN_BITRATE_KBPS} kbps')
        # 帧率
        if fps is None:
            errs.append('无法读取帧率')
        elif fps < MIN_FPS:
            errs.append(f'帧率 {fps} fps 低于 {MIN_FPS} fps')

        if errs:
            video['status'] = '✗ 视频参数错误'
            for e in errs:
                video['problems'].append(e)
                problems.append(f"{video['name']}: {e}")
            log(f"  ✗ {video['name']}: " + " | ".join(errs))
        else:
            br_str  = f"{br} kbps" if br else "?"
            fps_str = f"{fps} fps" if fps else "?"
            log(f"  ✓ {video['name']}: {w}×{h} | {codec.upper()} | {br_str} | {fps_str}")

    if not problems:
        log("  ✓ 所有视频分辨率/编码/码率检查通过")
    return problems


def check_folder(folder: str, log=print) -> dict:
    """
    对指定文件夹内的无字幕视频执行基础检查（命名/编号/序列 + 分辨率）。

    返回：
        {
            'video_data': [...],   # 每个文件的检查结果
            'problems': [...],     # 所有问题描述
        }
    """
    log("=" * 50)
    log(f"🔍 视频基础检查: {folder}")
    log("=" * 50)

    if not os.path.isdir(folder):
        log(f"  ✗ 路径不存在或不是文件夹: {folder}")
        return {'video_data': [], 'problems': [f'路径不存在: {folder}']}

    video_data = _load_video_files(folder)
    if not video_data:
        log("  ⚠️ 未找到视频文件")
        return {'video_data': [], 'problems': ['未找到视频文件']}

    log(f"  共找到 {len(video_data)} 个视频文件\n")

    log("📄 【格式检查】")
    log("-" * 30)
    problems = check_format(video_data, log=log)

    log("")
    log("📝 【命名规范检查】")
    log("-" * 30)
    problems += check_naming_and_sequence(video_data, log=log)

    log("")
    log("💹 【分辨率/编码/码率/帧率检查】")
    log("-" * 30)
    problems += check_resolution(video_data, log=log)

    log("\n" + "=" * 50)
    if problems:
        log(f"⚠️ 发现 {len(problems)} 个问题:")
        for p in problems:
            log(f"  • {p}")
    else:
        log("✓ 所有基础检查通过！")
    log("=" * 50)

    return {'video_data': video_data, 'problems': problems}


def check_files(files: list[str], log=print) -> dict:
    """
    对指定视频文件列表执行基础检查（支持任意目录层级，供远程上传场景使用）。

    返回结构与 check_folder 相同。
    """
    log("=" * 50)
    log(f"🔍 视频基础检查: {len(files)} 个文件")
    log("=" * 50)

    video_data = []
    for path in sorted(files, key=lambda p: os.path.basename(p).lower()):
        name = os.path.basename(path)
        video_data.append({
            'name': name,
            'path': path,
            'base_name': os.path.splitext(name)[0],
            'status': '待检查',
            'problems': [],
        })

    if not video_data:
        log("  ⚠️ 未找到视频文件")
        return {'video_data': [], 'problems': ['未找到视频文件']}

    log(f"  共找到 {len(video_data)} 个视频文件\n")

    log("📄 【格式检查】")
    log("-" * 30)
    problems = check_format(video_data, log=log)

    log("")
    log("📝 【命名规范检查】")
    log("-" * 30)
    problems += check_naming_and_sequence(video_data, log=log)

    log("")
    log("💹 【分辨率/编码/码率/帧率检查】")
    log("-" * 30)
    problems += check_resolution(video_data, log=log)

    log("\n" + "=" * 50)
    if problems:
        log(f"⚠️ 发现 {len(problems)} 个问题:")
        for p in problems:
            log(f"  • {p}")
    else:
        log("✓ 所有基础检查通过！")
    log("=" * 50)

    return {'video_data': video_data, 'problems': problems}


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print("用法: python video_checker.py <文件夹路径>")
        sys.exit(1)
    check_folder(sys.argv[1])
