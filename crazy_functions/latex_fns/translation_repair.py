# -*- coding: utf-8 -*-
r"""
补翻（translation repair）：
翻译完成后扫描 merge_translate_zh.tex 中残留的未翻译英文——
  1) LLM 漏翻回退的正文段落（管线标记为 TRANSFORM 但回复里被丢掉，静默回退英文）
  2) 被保护区规则挡住的 \section/\subsection/\subsubsection 标题
  3) 被“42行以内 begin-end 一律保护”兜底规则误伤的 ack 致谢环境
仅对这些目标重新调用 LLM 翻译、回填、重新编译，并把新 PDF 重新归档到译文库。
任何一步失败都回退到原始 tex/pdf，不影响已有产物。
"""
import os
import re
import shutil
from loguru import logger

pj = os.path.join

# 这些环境内部不翻译（图片、表格、公式、代码、算法、参考文献等）
PROTECTED_ENVS = {
    'figure', 'figure*', 'wrapfigure', 'wrapfigure*', 'table', 'table*', 'wraptable',
    'tabular', 'tabularx', 'align', 'align*', 'equation', 'equation*',
    'multline', 'multline*', 'gather', 'gather*', 'tikzpicture', 'groupplot', 'axis',
    'algorithm', 'algorithmic', 'lstlisting', 'verbatim', 'thebibliography',
    'minipage', 'minipage*', 'comment',
}  # 注意: 不要包含 document（正文全在 document 内）

TRANSLATE_INPUT = (
    "Below is a section from an English academic paper, translate it into Chinese. "
    "Do not modify any latex command such as \\section, \\cite, \\begin, \\item and equations. "
    "Answer me only with the translated text:"
)
TRANSLATE_SYS = "You are a professional translator."
MAX_TARGETS = 120  # 单次补翻的目标上限，防止异常情况下失控


def _strip_for_check(text):
    t = re.sub(r'\\[a-zA-Z@]+\*?(\[[^\]]*\])?', ' ', text)
    t = re.sub(r'[{}$\\&~^_]', ' ', t)
    return t


def _is_untranslated_prose(text):
    """英文占优且完全无中文的正文段落"""
    t = _strip_for_check(text)
    words = re.findall(r'[A-Za-z]{3,}', t)
    if len(words) < 6:
        return False
    return not re.search(r'[一-鿿]', t)


def _looks_english_line(line):
    """单行是否像英文正文行：无中文、去掉命令后仍含英文单词"""
    if re.search(r'[一-鿿]', line):
        return False
    t = _strip_for_check(line)
    return bool(re.search(r'[A-Za-z]{3,}', t))


def _protected_spans(tex):
    """返回所有受保护环境的字符区间 [(start, end), ...]（处理嵌套并合并重叠）"""
    spans = []
    stack = []  # (env_name, start_index)
    for m in re.finditer(r'\\(begin|end)\{([^}]+)\}', tex):
        if m.group(1) == 'begin':
            stack.append((m.group(2), m.start()))
        else:
            name = m.group(2)
            idx = None
            for j in range(len(stack) - 1, -1, -1):
                if stack[j][0] == name:
                    idx = j
                    break
            if idx is None:
                continue
            popped = stack[idx:]
            del stack[idx:]
            for env_name, st in popped:
                if env_name in PROTECTED_ENVS:
                    spans.append((st, m.end()))
    spans.sort()
    merged = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def _find_targets(tex):
    """返回修复目标 [(start, end, original, kind)]，kind ∈ {'title', 'paragraph'}"""
    targets = []

    # <------ 1) 未翻译的章节标题 ------>
    for m in re.finditer(r'\\(section|subsection|subsubsection)\*?\{([^{}]+)\}', tex):
        content = m.group(2)
        if re.search(r'[一-鿿]', content):
            continue
        if len(re.findall(r'[A-Za-z]{2,}', content)) < 1:
            continue
        # 只替换花括号内的文本
        targets.append((m.start(2), m.end(2), content, 'title'))

    # <------ 2) 未翻译的正文段落（含 ack 环境内部） ------>
    # 先算出受保护环境（公式/图/表/代码等）的字符区间；只在这些区间之外的文本里找英文段落，
    # 这样夹了行内公式环境的段落不会被整段误判为"受保护"而跳过
    spans = _protected_spans(tex)
    gaps = []
    last = 0
    for s, e in spans:
        if s > last:
            gaps.append((last, s))
        last = max(last, e)
    if last < len(tex):
        gaps.append((last, len(tex)))

    maketitle_pos = tex.find('\\maketitle')
    para_targets = []
    for gs, ge in gaps:
        gap = tex[gs:ge]
        glines = gap.split('\n')
        goffs = []
        p = 0
        for l in glines:
            goffs.append(p)
            p += len(l) + 1
        cur_start, cur_lines = None, []

        def flush():
            nonlocal cur_start, cur_lines
            if cur_lines:
                text = '\n'.join(cur_lines)
                para_targets.append((cur_start, cur_start + len(text), text))
            cur_start, cur_lines = None, []

        for i, line in enumerate(glines):
            abs_line_start = gs + goffs[i]
            if maketitle_pos >= 0 and abs_line_start <= maketitle_pos:
                flush()
                continue  # \maketitle 及之前的标题/作者区保持英文（学术惯例）
            if not _looks_english_line(line):
                flush()
                continue
            if cur_start is None:
                cur_start = abs_line_start
            cur_lines.append(line)
        flush()

    for start, end, text in para_targets:
        if re.search(r'\\(includegraphics|bibitem|bibliography)', text):
            continue
        if _is_untranslated_prose(text):
            targets.append((start, end, text, 'paragraph'))

    # 去掉被段落目标完整包含的标题目标，避免同一区域重复替换
    para_spans = [(t[0], t[1]) for t in targets if t[3] == 'paragraph']
    targets = [t for t in targets if not (t[3] == 'title' and any(ps <= t[0] and t[1] <= pe for ps, pe in para_spans))]

    targets.sort(key=lambda t: t[0])
    return targets[:MAX_TARGETS]


def _latex_sanity_ok(original, translated, kind='paragraph'):
    """翻译结果的基本完整性校验：环境配对、引用数量、花括号平衡"""
    if re.search(r'[一-鿿]', translated) is None:
        return False
    if translated.strip() == original.strip():
        return False
    if kind != 'title' and (len(translated) < len(original) * 0.15 or len(translated) > len(original) * 4):
        # 标题译文天然很短（如 Acknowledgements -> 致谢），不做长度比例校验
        return False
    for cmd in ('begin', 'end'):
        o = sorted(re.findall(rf'\\{cmd}\{{([^}}]+)\}}', original))
        t = sorted(re.findall(rf'\\{cmd}\{{([^}}]+)\}}', translated))
        if o != t:
            return False
    if original.count('\\cite') != translated.count('\\cite'):
        return False
    if translated.count('{') != translated.count('}'):
        return False
    return True


def _translate_one(text, llm_kwargs, kind):
    from request_llms.bridge_all import predict_no_ui_long_connection
    prompt = TRANSLATE_INPUT
    if kind == 'title':
        prompt = prompt.replace('a section from an English academic paper', 'a paper section title')
    result = predict_no_ui_long_connection(
        inputs=f"{prompt}\n\n{text}",
        llm_kwargs=llm_kwargs, history=[], sys_prompt=TRANSLATE_SYS,
        console_silence=True,
    )
    result = result.strip()
    # 去掉模型可能包裹的 markdown 代码块
    m = re.match(r'^```(?:latex|tex)?\s*\n?(.*?)\n?```$', result, re.DOTALL)
    if m:
        result = m.group(1).strip()
    return result


def repair_translation(project_folder, llm_kwargs, chatbot=None):
    """
    对 project_folder（workfolder）中的 merge_translate_zh.tex 执行补翻。
    成功：重新编译、更新 translation/ 缓存、重新归档译文库，返回统计 dict。
    失败：回退到原始文件，返回 None。
    """
    from crazy_functions.latex_fns.latex_toolbox import compile_latex_with_timeout, merge_pdfs

    tex_path = pj(project_folder, 'merge_translate_zh.tex')
    bak_path = pj(project_folder, 'merge_translate_zh.tex.repair_bak')
    if not os.path.exists(tex_path):
        logger.info('补翻: 未找到 merge_translate_zh.tex，跳过')
        return None

    with open(tex_path, 'r', encoding='utf-8') as f:
        tex = f.read()
    targets = _find_targets(tex)
    n_title = sum(1 for t in targets if t[3] == 'title')
    n_para = len(targets) - n_title
    if len(targets) == 0:
        logger.info('补翻: 未发现漏翻目标')
        return {'translated': 0, 'failed': 0}
    logger.info(f'补翻: 发现 {n_para} 个漏翻段落, {n_title} 个漏翻标题')

    shutil.copyfile(tex_path, bak_path)
    translated_count, failed_count = 0, 0
    replacements = []
    for start, end, original, kind in targets:
        try:
            result = _translate_one(original, llm_kwargs, kind)
            if not _latex_sanity_ok(original, result, kind):
                # 重试一次
                result = _translate_one(original, llm_kwargs, kind)
            if _latex_sanity_ok(original, result, kind):
                replacements.append((start, end, result))
                translated_count += 1
            else:
                failed_count += 1
                logger.info(f'补翻: 目标翻译未通过校验，保留原文: {original[:60]}...')
        except Exception as e:
            failed_count += 1
            logger.info(f'补翻: 调用失败，保留原文: {e}')

    if translated_count == 0:
        logger.info('补翻: 没有成功翻译任何目标，不改动文件')
        try:
            os.remove(bak_path)
        except OSError:
            pass
        return {'translated': 0, 'failed': failed_count}

    # 从后往前应用替换，保证偏移不失效
    new_tex = tex
    for start, end, result in sorted(replacements, key=lambda r: -r[0]):
        new_tex = new_tex[:start] + result + new_tex[end:]
    with open(tex_path, 'w', encoding='utf-8') as f:
        f.write(new_tex)

    # <------ 重新编译 ------>
    # 与主管线一致：检测到需要 xelatex 的宏包时必须用 xelatex，否则中文 PDF 会编译失败
    compiler = 'pdflatex'
    try:
        with open(tex_path, 'r', encoding='utf-8', errors='replace') as f:
            head = f.read(5000)
        if any(pkg in head for pkg in ['fontspec', 'xeCJK', 'xetex', 'unicode-math', 'xltxtra', 'xunicode']):
            compiler = 'xelatex'
    except Exception:
        pass
    compile_cmd = f'{compiler} -interaction=batchmode -file-line-error merge_translate_zh.tex'

    pdf_path = pj(project_folder, 'merge_translate_zh.pdf')
    pdf_bak = pdf_path + '.repair_bak'
    # compile_latex_with_timeout 不检查返回码，编译成败以"是否重新生成了PDF"为准
    if os.path.exists(pdf_path):
        shutil.move(pdf_path, pdf_bak)
    compile_latex_with_timeout(compile_cmd, project_folder)
    compile_latex_with_timeout(compile_cmd, project_folder)
    if not os.path.exists(pdf_path):
        logger.error('补翻: 重新编译失败，回退到原始 tex')
        shutil.copyfile(bak_path, tex_path)
        if os.path.exists(pdf_bak):
            shutil.move(pdf_bak, pdf_path)
        return None
    try:
        if os.path.exists(pdf_bak):
            os.remove(pdf_bak)
    except OSError:
        pass

    # <------ 更新缓存与译文库 ------>
    translation_dir = pj(project_folder, '..', 'translation')
    origin_pdf = pj(project_folder, 'merge.pdf')
    if os.path.exists(translation_dir):
        shutil.copyfile(pdf_path, pj(translation_dir, 'translate_zh.pdf'))
    if os.path.exists(origin_pdf):
        try:
            concat_pdf = pj(project_folder, 'comparison.pdf')
            merge_pdfs(origin_pdf, pdf_path, concat_pdf)
            if os.path.exists(translation_dir):
                shutil.copyfile(concat_pdf, pj(translation_dir, 'comparison.pdf'))
        except Exception as e:
            logger.info(f'补翻: 对照PDF生成失败（不影响译文）: {e}')
    try:
        from toolbox import archive_translation_to_library
        if os.path.exists(translation_dir):
            src_zh = pj(translation_dir, 'translate_zh.pdf')
            src_cmp = pj(translation_dir, 'comparison.pdf')
        else:
            # 上传PDF流程没有 translation 目录，直接从工作目录归档
            src_zh = pdf_path
            src_cmp = pj(project_folder, 'comparison.pdf')
        archive_translation_to_library(src_zh)
        if os.path.exists(src_cmp):
            archive_translation_to_library(src_cmp)
    except Exception as e:
        logger.info(f'补翻: 归档失败（不影响译文）: {e}')

    stats = {'translated': translated_count, 'failed': failed_count}
    logger.info(f'补翻完成: 重翻 {translated_count} 处, 失败保留原文 {failed_count} 处')
    if chatbot is not None:
        chatbot.append(['补翻完成', f'检测到翻译遗漏并已重新翻译 {translated_count} 处（含标题与致谢），未能翻译保留原文 {failed_count} 处。新PDF已重新编译并归档到译文库。'])
    return stats
