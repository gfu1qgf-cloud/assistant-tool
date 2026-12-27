"""Read bundled prompt rules as data; freeze them per job, never execute them."""
import hashlib
import json
from pathlib import Path
import re
from model.AppDataStorage import data_file

SKILL_ID = 'lzx4-biblical-image-prompts'
SKILL_TITLE = 'LZX4 圣经图片提示词'
VERSION = '2026-12-25-night-blue-fix-v2'
FILES = ('SKILL.md', 'references/jesus-appearance.md', 'references/biblical-continuity.md',
         'references/scene-playbook.md', 'references/reference-fidelity.md', 'references/output-examples.md')

STYLE_SKILL_ID = 'style-preserving-image-prompts'
STYLE_SKILL_TITLE = '保留原图画风 · 生图提示词'
STYLE_VERSION = '2026-12-25-style-preserve-v1'
STYLE_FILES = ('SKILL.md', 'references/style-preservation.md', 'references/reference-fidelity.md',
               'references/jesus-appearance.md', 'references/biblical-continuity.md')

SKILLS = {
    SKILL_ID: {
        'title': SKILL_TITLE,
        'version': VERSION,
        'files': FILES,
        'note': '文字为主，图片可选；固定写实电影圣经审美，已修复夜景保时段与蓝衣保留；点击生成后才继续生图。',
    },
    STYLE_SKILL_ID: {
        'title': STYLE_SKILL_TITLE,
        'version': STYLE_VERSION,
        'files': STYLE_FILES,
        'note': '优先锁定参考图的原有画风与媒介（油画/水彩/插画/彩绘玻璃/3D/写实等），不强制归一成单一风格；保留夜景与蓝衣。',
    },
    'solemn-style-explore': {
        'title': '庄重明亮 · 自动画风探索',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'auto',
        'note': '按图号有计划地探索不同成熟艺术媒介；高创新换画风，低创新克制调整，内容不跑题。',
    },
    'solemn-classical-oil': {
        'title': '古典油画 · 明亮罩染',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '成熟古典布面油画，透明罩染、通透暖白高光和细腻可见笔触。',
    },
    'solemn-fine-art-watercolor': {
        'title': '精细淡彩 · 通透水彩',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '成人比例的精细水彩和淡彩，透明纸白、清澈层次，拒绝稚嫩绘本。',
    },
    'solemn-digital-fine-art': {
        'title': '高精细半写实 · 宗教艺术质感',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '成熟精致的半写实数字绘画，保留艺术造型和明亮质感，不强行转换为照片。',
    },
    'solemn-stained-glass': {
        'title': '彩绘玻璃 · 宝石色透光',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '如精致传统彩绘玻璃艺术，清透宝石色、完整铅线、庄重构图。',
    },
    'solemn-fresco-tempera': {
        'title': '古典矿物彩 · 壁画蛋彩',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '古典矿物颜料、细密哑光色阶、优雅古墙或木板材质，高明度而不陈旧。',
    },
    'solemn-mosaic-art': {
        'title': '镶嵌马赛克 · 金箔釉彩',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '精致釉面小型镶嵌颗粒、克制局部金箔、华丽但庄严，层次明亮。',
    },
    'solemn-marble-relief': {
        'title': '大理石浅浮雕 · 精雕细琢',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '高雅石材与细腻浅浮雕，真实光影、衣纹、人像，不做塑料玩偶。',
    },
    'solemn-engraved-art': {
        'title': '古典版画 · 精致手工淡彩',
        'version': '2026-12-26-solemn-style-v1',
        'files': ('SKILL.md',),
        'style_strategy': 'fixed',
        'note': '细密刻线与手工淡彩、明亮纸白、高级古典插画气质，不做暗沉黑白。',
    },
}
SKILL_IDS = tuple(SKILLS)
SKILL_CHOICES = tuple((skill_id, meta['title']) for skill_id, meta in SKILLS.items())


def skill_title(identifier):
    meta = SKILLS.get(identifier)
    return meta['title'] if meta else ''


def skill_note(identifier):
    meta = SKILLS.get(identifier)
    return meta['note'] if meta else ''


def style_innovation_note(identifier, level):
    strategy = SKILLS.get(identifier, {}).get('style_strategy')
    if not strategy:
        return None
    if strategy == 'auto':
        if level == 0:
            return '画风忠实：尽量保留原有媒介，只精修呈现；无图时选择庄重明亮的适合媒介。'
        if level <= 30:
            return '轻度画风创新：主要变化原媒介内的笔触、色彩、光影与质感，不改主题、人物、姿态及指定时段。'
        if level <= 70:
            return '中度画风创新：依版本探索不同成熟艺术媒介，保持主体身份、衣着和核心画面内容。'
        return '高度画风创新：跨媒介探索并明显改变艺术技法与材质，不用换题材代替创新；庄重、明亮、成熟及明确约束始终保留。'
    return ('所选画风为目标媒介。' + (
        '极低创新：忠实原画面内容并精确转译为所选画风。' if level == 0 else
        '轻度创新：围绕所选画风微调笔触与色层。' if level <= 30 else
        '中度创新：在所选画风内多样化材质、配色和布光。' if level <= 70 else
        '高度创新：充分探索所选媒介的艺术技法和表现力，但不切换成另一媒介或更换核心内容。'
    ))


def _digest(snapshot):
    value = {key: snapshot[key] for key in ('id', 'version', 'documents')}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def load_snapshot(identifier):
    if identifier == 'none':
        return None
    meta = SKILLS.get(identifier)
    if meta is None:
        raise ValueError('未知图片提示词SKILL，请重新选择。')
    root = Path(__file__).with_name('skills') / identifier
    documents = {}
    for relative in meta['files']:
        path = root / relative
        if not path.is_file() or path.stat().st_size > 40000:
            raise ValueError('SKILL资源缺失或过大：' + relative)
        documents[relative] = data_file(path).read_text(encoding='utf-8-sig')
    result = {'id': identifier, 'version': meta['version'], 'documents': documents}
    result['sha256'] = _digest(result)
    return result


def validate_snapshot(value):
    skill_id = value.get('id') if isinstance(value, dict) else None
    meta = SKILLS.get(skill_id)
    if (not isinstance(value, dict) or meta is None or not isinstance(value.get('version'), str)
            or not isinstance(value.get('documents'), dict) or set(value['documents']) != set(meta['files'])
            or any(not isinstance(text, str) or len(text) > 25000 for text in value['documents'].values())
            or sum(len(text) for text in value['documents'].values()) > 80000
            or value.get('sha256') != _digest(value)):
        raise ValueError('任务SKILL快照损坏，未改用其他规则或提交生图。')
    return value


def selected_documents(snapshot, prompt, has_references):
    validate_snapshot(snapshot)
    skill_id = snapshot['id']
    if SKILLS[skill_id].get('style_strategy'):
        return list(SKILLS[skill_id]['files'])
    if skill_id == STYLE_SKILL_ID:
        chosen = ['SKILL.md', 'references/style-preservation.md', 'references/reference-fidelity.md']
        if has_references or re.search(r'耶稣|基督|圣子|jesus|christ', prompt, re.I):
            chosen.append('references/jesus-appearance.md')
        if has_references or re.search(r'受难|十字|钉|伤痕|安葬|墓|复活|升天|crucifix|resurrec|burial', prompt, re.I):
            chosen.append('references/biblical-continuity.md')
        return chosen
    chosen = ['SKILL.md', 'references/reference-fidelity.md']
    if has_references or re.search(r'耶稣|基督|圣子|jesus|christ', prompt, re.I):
        chosen.append('references/jesus-appearance.md')
    if has_references or re.search(r'受难|十字|钉|伤痕|安葬|墓|复活|升天|crucifix|resurrec|burial', prompt, re.I):
        chosen.append('references/biblical-continuity.md')
    if has_references or re.search(r'十字|墓|祷告|天堂|天国|绿幕|蓝幕|救援|救助|圣婴|圣诞|教堂|讲道|牧羊|海浪|nativity|prayer|heaven|rescue', prompt, re.I):
        chosen.append('references/scene-playbook.md')
    return chosen


def instructions(snapshot, prompt, has_references):
    names = selected_documents(snapshot, prompt, has_references)
    return '\n\n'.join('--- ' + name + ' ---\n' + snapshot['documents'][name] for name in names)
