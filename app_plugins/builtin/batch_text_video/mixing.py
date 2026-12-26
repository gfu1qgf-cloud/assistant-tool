"""Narration timing stays intact; optional room effects belong to voice only."""
import math


def audio_graph(settings, duration, voice_index=None, music_index=None, music=None, original_audio=False, *, original_speed=None, voice_ir_index=None, music_input=None, music_start=None, original_input=None, extra_sources=(), extra_track_inputs=(), visualizer_taps=None):
    from .voice_effects import active, append_effect
    from .audio_track_fx import track_filter_chain, track_filter_chain_from_fx
    graph, sources = [], []
    voice = voice_index is not None
    voice_fx = voice and active(settings)
    if voice:
        voice_chain = (f"[{voice_index}:a]asetpts=PTS-STARTPTS,aresample=48000,"
                       f"aformat=channel_layouts=stereo,volume={settings['voice_volume']/100}")
        voice_track_filters = track_filter_chain(settings, "voice")
        if voice_track_filters:
            voice_chain += "," + ",".join(voice_track_filters)
        voice_chain += f",apad=whole_dur={duration:.9f},atrim=duration={duration:.9f}[voice]"
        graph.append(voice_chain)
        sources.append(append_effect(graph, settings, voice_ir_index, duration,
            sidechain=music_index is not None and settings['voice_duck']) if voice_fx else '[voice]')
    if music_index is not None:
        volume = settings["voice_music_volume"] if voice else settings["music_volume"]
        source = music_input or f'[{music_index}:a]'
        start = music['start'] if music_start is None else music_start
        chain = (f"{source}atrim=start={start:.9f}:duration={duration:.9f},asetpts=PTS-STARTPTS,"
                 f"aresample=48000,aformat=channel_layouts=stereo,volume={volume/100}")
        music_track_filters = track_filter_chain(settings, "music")
        if music_track_filters:
            chain += "," + ",".join(music_track_filters)
        if voice and settings["voice_eq"]:
            chain += f",equalizer=f={settings['eq_frequency']}:t=o:w={settings['eq_width']}:g={settings['eq_gain']}"
        fade = min(float(settings["fade_seconds"]), duration/2)
        chain += f",afade=t=in:d={fade:.9f},afade=t=out:st={duration-fade:.9f}:d={fade:.9f}"
        if voice_fx and settings['voice_duck']:
            chain += ',asetnsamples=n=1024:p=1'
        graph.append(chain + "[music]")
        if voice and settings["voice_duck"]:
            graph[-1] = graph[-1].replace("[music]", "[music_raw]")
            if not voice_fx:
                graph.append("[voice]asplit=2[voice_mix][voice_side]")
                sources[0] = "[voice_mix]"
            threshold = math.pow(10, float(settings["duck_threshold_db"])/20)
            graph.append(f"[music_raw][voice_side]sidechaincompress=threshold={threshold:.9f}:"
                         f"ratio={settings['duck_ratio']}:attack={settings['duck_attack_ms']}:"
                         f"release={settings['duck_release_ms']}:makeup=1:detection=rms[music]")
        sources.append("[music]")
    if visualizer_taps:
        positions = {}
        if voice:
            positions['voice'] = 0
        if music_index is not None:
            positions['music'] = int(voice)
        for role, outputs in visualizer_taps.items():
            position = positions[role]
            base, mixed = sources[position], f'[{role}_for_mix]'
            graph.append(f'{base}asplit={len(outputs)+1}{mixed}' + ''.join(f'[{tag}]' for tag in outputs))
            sources[position] = mixed
    if original_audio and settings["keep_audio"] and not voice:
        chain = (original_input or "[0:a]")+"asetpts=PTS-STARTPTS"
        if original_speed is not None:
            if isinstance(original_speed, bool) or not isinstance(original_speed, (int, float)) or not math.isfinite(original_speed) or not .05 <= original_speed <= 1:
                raise ValueError("背景原声的适配速度无效。")
            speed = original_speed
            while speed < .5:
                chain += ",atempo=0.5"; speed /= .5
            if speed < .999999: chain += f",atempo={speed:.12f}"
            chain += f",apad=whole_dur={duration:.9f},atrim=duration={duration:.9f}"
        orig_track_filters = track_filter_chain(settings, "original")
        if orig_track_filters:
            chain += ",aresample=48000,aformat=channel_layouts=stereo," + ",".join(orig_track_filters)
        graph.append(chain+"[original]")
        sources.append("[original]")
    for idx, (inp_index, trk) in enumerate(extra_track_inputs or (), 1):
        start_s = max(0.0, float(trk.get("start_seconds", 0.0) or 0.0))
        if start_s >= duration:
            continue
        avail = max(0.05, duration - start_s)
        vol = max(0.0, float(trk.get("volume", 100) or 0.0)) / 100.0
        echain = (
            f"[{inp_index}:a]asetpts=PTS-STARTPTS,aresample=48000,"
            f"aformat=channel_layouts=stereo,volume={vol:.4f}"
        )
        efilters = track_filter_chain_from_fx(trk.get("fx"))
        if efilters:
            echain += "," + ",".join(efilters)
        fade = min(max(0.0, float(trk.get("fade_seconds", 0.0) or 0.0)), avail / 2.0)
        echain += f",atrim=duration={avail:.9f}"
        if fade > 0.001:
            echain += f",afade=t=in:d={fade:.9f},afade=t=out:st={max(0.0, avail - fade):.9f}:d={fade:.9f}"
        if start_s > 0.001:
            delay_ms = int(round(start_s * 1000.0))
            echain += f",adelay={delay_ms}|{delay_ms}"
        echain += f",apad=whole_dur={duration:.9f},atrim=duration={duration:.9f}[extra_trk_{idx}]"
        graph.append(echain)
        sources.append(f"[extra_trk_{idx}]")
    sources.extend(extra_sources)
    if not sources:
        return graph, False
    if len(sources) > 1:
        graph.append("".join(sources) + f"amix=inputs={len(sources)}:duration=longest:normalize=0[mixed]")
        source = "[mixed]"
    else:
        source = sources[0]
    graph.append(source + f"alimiter=limit=0.95:level=false:latency=true,atrim=duration={duration:.9f}[a]")
    return graph, True
