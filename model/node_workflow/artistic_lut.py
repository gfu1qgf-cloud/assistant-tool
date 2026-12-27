"""Original display-referred SDR artistic looks; no downloaded LUTs."""
PRESETS = (
    ("bright_clean", "清透明亮", (.025,.92,1.02,1.04,.005,0.)),
    ("warm_gold", "温暖金光", (.012,.96,1.04,1.08,.045,0.)),
    ("cool_blue", "清冷蓝调", (.025,.95,1.03,.98,0.,.045)),
    ("classic_soft", "古典柔光", (.038,.95,.91,.88,.022,.012)),
    ("vivid_clear", "鲜艳清晰", (.010,.94,1.07,1.20,.012,.002)),
)
_PARAMS = {key: params for key, _label, params in PRESETS}
ARTISTIC_LOOKS = tuple((key+suffix, label+extra, "原创SDR外观调色，33³精细LUT")
    for key,label,_ in PRESETS for suffix,extra in (("", ""), ("_green", " · 绿幕保护")))
def clamp(x):
    return min(1., max(0., x))
def artistic_size(style):
    return 33 if style.removesuffix("_green") in _PARAMS else None
def artistic_rgb(style, r, g, b):
    lift,gamma,contrast,sat,warm,cool = _PARAMS[style.removesuffix("_green")]
    source=(r,g,b)
    adjusted=tuple(clamp((clamp(x+lift*(1-x))**gamma-.5)*contrast+.5) for x in source)
    luma=sum(x*w for x,w in zip(adjusted,(.2126,.7152,.0722)))
    mid=4*luma*(1-luma)
    result=tuple(clamp(luma+(x-luma)*sat+mid*shift) for x,shift in zip(adjusted,(warm-cool*.65,warm*.26+cool*.10,cool-warm*.70)))
    if style.endswith("_green"):
        k=clamp((g-max(r,b)-.04)/.22)*clamp((g-.16)/.17)
        k=k*k*(3-2*k)
        result=tuple(y*(1-k)+x*k for x,y in zip(source,result))
    return result

def cube_text(style, strength=1.):
    if not artistic_size(style) or not 0 <= strength <= 1:
        raise ValueError("LUT预设或强度无效。")
    n=33
    lines=['TITLE "AssistantTool original artistic SDR look"',f'LUT_3D_SIZE {n}','DOMAIN_MIN 0 0 0','DOMAIN_MAX 1 1 1']
    for b in range(n):
        for g in range(n):
            for r in range(n):
                src=(r/(n-1),g/(n-1),b/(n-1))
                lines.append(" ".join(f"{(1-strength)*x+strength*y:.8f}" for x,y in zip(src,artistic_rgb(style,*src))))
    return "\n".join(lines)+"\n"
