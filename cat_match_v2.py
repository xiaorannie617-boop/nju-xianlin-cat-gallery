import re
from pathlib import Path
import json
import tempfile
import threading
from functools import wraps
from collections import Counter
import hashlib
import numpy as np
from openpyxl import load_workbook



# ============================================================
# 1. 模型
# ============================================================

import os

LOCAL_MODEL_PATH = r"C:\Users\20693\.cache\modelscope\models\AI-ModelScope--bge-small-zh-v1.5\snapshots\master"

if os.getenv("MAOYUAN_MODEL_PATH"):
    MODEL_PATH = os.environ["MAOYUAN_MODEL_PATH"]
elif os.path.exists(LOCAL_MODEL_PATH):
    print("使用本地《猫苑》匹配模型：", LOCAL_MODEL_PATH)
    MODEL_PATH = LOCAL_MODEL_PATH
else:
    print("本地模型不存在，使用在线模型：BAAI/bge-small-zh-v1.5")
    MODEL_PATH = "BAAI/bge-small-zh-v1.5"

model = None


# ============================================================
# 2. 读取新版《猫苑》
# ============================================================

wb = load_workbook("Maoyuan_new_database.xlsx", read_only=True, data_only=True)
ws = wb.active

headers = [cell.value for cell in ws[1]]

rows = []
for row in ws.iter_rows(min_row=2, values_only=True):
    rows.append(dict(zip(headers, row)))

wb.close()

print("《猫苑》原始记录：", len(rows))


# ============================================================
# 3. 拆成句子
# ============================================================

sentences = []

for row in rows:

    text = str(row["原文"])

    parts = re.split(
        r"[。！？；\n]",
        text
    )

    for part in parts:

        part = part.strip()

        if len(part) >= 8:

            sentences.append({
                "编号": row["编号"],
                "原文": part
            })


print("《猫苑》拆句后：", len(sentences))

# ============================================================
# 3.5 预先计算《猫苑》所有句子的语义向量
# ============================================================

model = None
maoyuan_vectors = None


_model_init_lock = threading.Lock()
_encode_lock = threading.Lock()


def serialized_initialization(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        with _model_init_lock:
            return func(*args, **kwargs)
    return wrapper


CACHE_PATH = Path(__file__).with_name("maoyuan_vectors.npz")
MODEL_KEY = os.getenv("MAOYUAN_MODEL_KEY", "BAAI/bge-small-zh-v1.5")
REVISION = os.getenv("MAOYUAN_MODEL_REVISION")
CACHE_KEY = hashlib.sha256(json.dumps(
    [MODEL_KEY, REVISION, "normalized-v1", sentences], ensure_ascii=False,
    default=str, sort_keys=True,
).encode("utf-8")).hexdigest()


def load_vectors(dimension):
    try:
        with np.load(CACHE_PATH, allow_pickle=False) as cached:
            if cached["key"].item() != CACHE_KEY:
                raise ValueError("cache key mismatch")
            vectors = cached["vectors"]
            if (vectors.shape != (len(sentences), dimension)
                    or vectors.dtype != np.float32 or not np.isfinite(vectors).all()):
                raise ValueError("invalid vector array")
            return vectors
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, EOFError) as error:
        print(f"MAOYUAN_VECTOR_CACHE_INVALID {error}", flush=True)
        return None


def save_vectors():
    with tempfile.NamedTemporaryFile(dir=CACHE_PATH.parent, suffix=".npz", delete=False) as handle:
        temporary = Path(handle.name)
    try:
        np.savez_compressed(temporary, key=CACHE_KEY, vectors=maoyuan_vectors)
        temporary.replace(CACHE_PATH)
    finally:
        temporary.unlink(missing_ok=True)


@serialized_initialization
def initialize_model(*, rebuild=False):
    global model, maoyuan_vectors
    if not rebuild and model is not None and maoyuan_vectors is not None:
        return
    # Import the heavy runtime only when a match is actually requested.
    print("正在加载《猫苑》匹配模型（CPU低内存模式）……", flush=True)
    import gc
    import torch
    from sentence_transformers import SentenceTransformer
    torch.set_num_threads(1)
    model_options = {"revision": REVISION} if REVISION else {}
    try:
        # Cached weights do not need an outbound model hub check at runtime.
        pending_model = SentenceTransformer(MODEL_PATH, device="cpu", local_files_only=True, **model_options)
    except OSError:
        pending_model = SentenceTransformer(MODEL_PATH, device="cpu", **model_options)
    pending_model.eval()
    pending_vectors = None if rebuild else load_vectors(pending_model.get_sentence_embedding_dimension())
    if pending_vectors is not None:
        model, maoyuan_vectors = pending_model, pending_vectors
        print(f"MAOYUAN_VECTOR_CACHE_HIT sentences={len(sentences)}", flush=True)
        return
    print("MAOYUAN_VECTOR_CACHE_MISS", flush=True)
    if not rebuild:
        raise RuntimeError("Run build_maoyuan_vectors.py before deployment")
    total = len(sentences)
    print(f"正在预计算《猫苑》句子向量：共{total}句，每批1句……", flush=True)
    # Keep the existing model, sentence text, normalization and scoring unchanged.
    # Calling encode in small groups releases per-call workspaces regularly.
    try:
        for start in range(0, total, 8):
            texts = [item["原文"] for item in sentences[start:start + 8]]
            with torch.inference_mode():
                part = pending_model.encode(texts, batch_size=1,
                    normalize_embeddings=True, convert_to_numpy=True,
                    show_progress_bar=False)
            if pending_vectors is None:
                pending_vectors = np.empty((total, part.shape[1]), dtype=part.dtype)
            pending_vectors[start:start + len(part)] = part
            del part
            if start % 128 == 0 or start + 8 >= total:
                print(f"《猫苑》向量进度：{min(start + 8, total)}/{total}", flush=True)
            gc.collect()
        if pending_vectors is None:
            raise ValueError("《猫苑》没有可用于匹配的句子")
    except BaseException:
        del pending_model, pending_vectors
        gc.collect()
        raise
    # Publish both only after successful initialization.
    model, maoyuan_vectors = pending_model, pending_vectors
    print("《猫苑》句子向量预计算完成！", flush=True)


# ============================================================
# 4. 给猫咪生成现代特征
# ============================================================

def build_features(cat):

    features = []

    # personality
    personality = str(cat.get("性格", "")).strip()

    if personality:

        # ============================================================
        # 性格正负方向
        # ============================================================

        personality_text = (
                str(cat.get("性格", "")) +
                " " +
                str(cat.get("常见行为", ""))
        )

        personality_direction = personality_direction_evidence(
            personality_text
        )

        # ============================================================
        # 构建性格特征
        # ============================================================

        feature = f"猫的性格是{personality}。"

        # 加入常见行为中的性格信息
        behavior = str(cat.get("常见行为", "")).strip()

        if behavior:
            behavior_parts = re.split(
                r"[，,、；;。]",
                behavior
            )

            personality_related_parts = []

            for part in behavior_parts:
                part = part.strip()

                if len(part) < 2:
                    continue

                part_direction = personality_direction_evidence(part)

                if (
                        part_direction["positive_words"]
                        or part_direction["negative_words"]
                ):
                    personality_related_parts.append(part)

            if personality_related_parts:
                feature += (
                        " 与性格有关的常见行为："
                        + "；".join(personality_related_parts)
                        + "。"
                )

        # 明确告诉后面的匹配程序：
        # 这个猫有哪些正向性格、哪些负向性格
        if personality_direction["positive_words"]:
            feature += (
                    " 正向性格特征："
                    + "、".join(
                personality_direction["positive_words"]
            )
                    + "。"
            )

        if personality_direction["negative_words"]:
            feature += (
                    " 负向性格特征："
                    + "、".join(
                personality_direction["negative_words"]
            )
                    + "。"
            )

        features.append({
            "类型": "性格",
            "特征": feature
        })

    # ========================================================
    # 2. 常见行为
    # ========================================================

    behavior = str(
        cat.get("常见行为", "")
    ).strip()

    if behavior:

        behavior_parts = re.split(
            r"[，,、；;。]",
            behavior
        )

        for part in behavior_parts:

            part = part.strip()

            if len(part) < 2:
                continue

            # ------------------------------------------------
            # 捕猎 / 驱赶 / 除害
            # ------------------------------------------------

            if (
                "赶走虫子" in part
                or "赶走" in part
                or "驱赶" in part
                or "捕捉" in part
                or (
                    "捕" in part
                    and (
                        "鼠" in part
                        or "虫" in part
                        or "动物" in part
                    )
                )
            ):

                features.append({

                    "类型": "捕猎行为",

                    "特征": (
                        "猫能够主动捕捉、驱赶或消灭其他动物，"
                        "尤其能够处理会危害人类生活的害物，"
                        "这种行为能够帮助人类减少动物造成的危害。"
                    )

                })

            # ------------------------------------------------
            # 抱、摸、抚摸
            # ------------------------------------------------

            elif (
                "抱" in part
                or "摸" in part
                or "抚摸" in part
            ):

                features.append({

                    "类型": "亲人行为",

                    "特征": (
                        "猫愿意接受人的拥抱和抚摸，"
                        "不抗拒人与猫的身体接触，"
                        "表现出亲近人的性情。"
                    )

                })

            # ------------------------------------------------
            # 身体气味
            # ------------------------------------------------

            elif (
                "臭" in part
                or "气味" in part
                or "味道" in part
                or "口臭" in part
                or "牙臭" in part
            ):

                features.append({

                    "类型": "身体特征",

                    "特征": (
                        "猫的口腔、牙齿或身体可能存在明显气味。"
                    )

                })

            # ------------------------------------------------
            # 其他行为
            # ------------------------------------------------

            else:

                features.append({

                    "类型": "其他行为",

                    "特征": part

                })

    # ========================================================
    # 3. 毛色
    # ========================================================

    fur = str(
        cat.get("毛色", "")
    ).strip()

    if fur:

        features.append({

            "类型": "毛色",

            "特征":
                f"猫的毛色是{fur}。"

        })

    # ========================================================
    # 注意：
    #
    # 体型不会加入现代特征
    # ========================================================

    return features


# ============================================================
# 5. 捕猎行为证据
# ============================================================

def behavior_evidence(text):

    score = 0
    reasons = []

    # --------------------------------------------------------
    # 1. 反向 / 否定行为
    # --------------------------------------------------------

    negative_patterns = [

        "反以导鼠",
        "导鼠",
        "不捕鼠",
        "不捕",
        "未捕鼠",
        "未捕",
        "无所捕",
        "非捕",
        "不能捕"

    ]

    found_negative = []

    for word in negative_patterns:

        if word in text:

            found_negative.append(word)

    if found_negative:

        score -= 5

        reasons.append(

            "存在反向/否定行为：" +

            "、".join(found_negative)

        )

    # --------------------------------------------------------
    # 2. 猫 / 貍明确实施捕猎行为
    # --------------------------------------------------------

    cat_action_patterns = [

        r"(猫|貍).{0,5}(捕|食|搜|降|驱|除|执)",

        r"(猫|貍).{0,8}(善于|善).{0,5}(捕|食|搜|降|驱|除|执)",

        r"(猫|貍).{0,5}(以|来).{0,5}(捕|食|搜|降|驱|除|执)",

        r"(猫|貍).{0,5}(方|正在).{0,5}(捕|食)"

    ]

    explicit_cat_action = False

    for pattern in cat_action_patterns:

        if re.search(
            pattern,
            text
        ):

            explicit_cat_action = True

            score += 4

            reasons.append(
                "猫/貍明确实施行为"
            )

            break

    # --------------------------------------------------------
    # 3. 具体行为词
    # --------------------------------------------------------

    if explicit_cat_action:

        action_words = [

            "捕",
            "捕鼠",
            "捕虫",
            "食鼠",
            "食虫",
            "搜穴",
            "降鼠",
            "除害",
            "驱除",
            "驱鼠",
            "除鼠",
            "鼠耗",
            "执鼠"

        ]

        found_actions = []

        for word in action_words:

            if word in text:

                found_actions.append(word)

        if found_actions:

            score += min(
                len(found_actions),
                2
            )

            reasons.append(

                "行为词：" +

                "、".join(found_actions)

            )

    # --------------------------------------------------------
    # 4. 人利用猫
    # --------------------------------------------------------

    human_use_patterns = [

        "多取猫",
        "取猫",
        "挖去",
        "以警",
        "利用猫",
        "用猫",
        "使猫"

    ]

    found_human_use = []

    for pattern in human_use_patterns:

        if pattern in text:

            found_human_use.append(pattern)

    if found_human_use:

        score -= 5

        reasons.append(

            "疑似人利用猫：" +

            "、".join(found_human_use)

        )

    return score, reasons

# ============================================================
# 正负性格词库
# ============================================================

POSITIVE_PERSONALITY_WORDS = [
    "亲人",
    "亲近人",
    "亲近",
    "黏人",
    "粘人",
    "温顺",
    "温和",
    "驯良",
    "驯熟",
    "乖",
    "友好",
    "善媚",
    "和柔",
    "恋旧",
    "依守",
    "依人",
    "亲昵",
    "不怕人",
    "喜欢人",
    "喜欢亲近",
    "善解人意",
    "讨人喜欢",
    "讨喜"
]


NEGATIVE_PERSONALITY_WORDS = [
    "挠人",
    "抓人",
    "抓伤人",
    "咬人",
    "咬伤人",
    "凶",
    "凶猛",
    "凶狠",
    "攻击",
    "攻击人",
    "暴躁",
    "暴烈",
    "暴",
    "不驯",
    "不驯服",
    "桀骜",
    "桀骜不驯",
    "雄桀",
    "顽劣",
    "顽皮",
    "野",
    "野性",
    "怕人",
    "警惕",
    "易惊",
    "容易受惊",
    "惊",
    "没有猫德"
]


def personality_direction_evidence(text):
    """
    判断一段文字中是否存在正向 / 负向性格证据。

    返回：
        {
            "positive": 正向词数量,
            "negative": 负向词数量,
            "positive_words": [...],
            "negative_words": [...]
        }
    """

    if not text:
        return {
            "positive": 0,
            "negative": 0,
            "positive_words": [],
            "negative_words": []
        }

    text = str(text)

    positive_words = [
        word
        for word in POSITIVE_PERSONALITY_WORDS
        if word in text
    ]

    negative_words = [
        word
        for word in NEGATIVE_PERSONALITY_WORDS
        if word in text
    ]

    return {
        "positive": len(positive_words),
        "negative": len(negative_words),
        "positive_words": positive_words,
        "negative_words": negative_words
    }

def human_affection_evidence(text):

    score = 0
    reasons = []

    # --------------------------------------------------------
    # 强相关词
    # --------------------------------------------------------

    strong_words = [

        "驯良",
        "驯熟",
        "和柔",
        "善媚",
        "依守不离",
        "依恋",
        "恋旧",
        "解人意",
        "得人爱护"

    ]

    found_strong = []

    for word in strong_words:

        if word in text:

            found_strong.append(word)

    if found_strong:

        score += min(
            len(found_strong) * 2,
            6
        )

        reasons.append(

            "亲人/驯熟特征：" +

            "、".join(found_strong)

        )

    # --------------------------------------------------------
    # 一般相关词
    # --------------------------------------------------------

    normal_words = [

        "人意",
        "如人意",
        "爱护"

    ]

    found_normal = []

    for word in normal_words:

        if word in text:

            found_normal.append(word)

    if found_normal:

        score += min(
            len(found_normal),
            2
        )

        reasons.append(

            "人与猫关系：" +

            "、".join(found_normal)

        )

    # --------------------------------------------------------
    # 明显负面
    # --------------------------------------------------------

    negative_words = [

        "不驯",
        "暴戾",
        "咬人"

    ]

    found_negative = []

    for word in negative_words:

        if word in text:

            found_negative.append(word)

    if found_negative:

        score -= 3

        reasons.append(

            "可能不亲人：" +

            "、".join(found_negative)

        )

    return score, reasons


# ============================================================
# 7. 身体特征证据
# ============================================================

def body_feature_evidence(text):

    score = 0
    reasons = []

    # --------------------------------------------------------
    # 非常直接的气味表达
    # --------------------------------------------------------

    strong_words = [

        "猫牙臭",
        "牙臭",
        "口臭"

    ]

    found_strong = []

    for word in strong_words:

        if word in text:

            found_strong.append(word)

    if found_strong:

        score += 4

        reasons.append(

            "直接描述气味：" +

            "、".join(found_strong)

        )

    # --------------------------------------------------------
    # 一般“臭”
    # --------------------------------------------------------

    if "臭" in text:

        score += 2

        reasons.append(
            "出现“臭”"
        )

    return score, reasons


# ============================================================
# 8. 语境过滤
# ============================================================

def context_penalty(text):

    penalty = 0
    reasons = []

    # --------------------------------------------------------
    # 梦境 / 占卜
    # --------------------------------------------------------

    dream_words = [

        "梦猫",
        "梦见猫",
        "梦猫捕鼠",
        "梦中",
        "梦占"

    ]

    found_dream = []

    for word in dream_words:

        if word in text:

            found_dream.append(word)

    if found_dream:

        penalty -= 5

        reasons.append(

            "梦境/占卜语境：" +

            "、".join(found_dream)

        )

    # --------------------------------------------------------
    # 非真实猫
    # --------------------------------------------------------

    object_words = [

        "大铁猫",
        "石猫",
        "木猫",
        "铜猫",
        "泥猫"

    ]

    found_objects = []

    for word in object_words:

        if word in text:

            found_objects.append(word)

    if found_objects:

        penalty -= 5

        reasons.append(

            "非真实猫对象：" +

            "、".join(found_objects)

        )

    # --------------------------------------------------------
    # 超自然语境
    # --------------------------------------------------------

    supernatural_words = [

        "猫鬼",
        "猫精",
        "猫妖"

    ]

    found_supernatural = []

    for word in supernatural_words:

        if word in text:

            found_supernatural.append(word)

    if found_supernatural:

        penalty -= 5

        reasons.append(

            "超自然语境：" +

            "、".join(found_supernatural)

        )

    return penalty, reasons


# ============================================================
# 9. 单个特征召回候选
# ============================================================

def encode_features(texts):
    initialize_model()
    with _encode_lock:
        return model.encode(texts, batch_size=min(4, len(texts)), normalize_embeddings=True,
                            convert_to_numpy=True, show_progress_bar=False)


def get_candidates(feature, feature_type, candidate_n=20, feature_vector=None):
    if feature_vector is None:
        feature_vector = encode_features([feature])[0]

    similarities = np.dot(maoyuan_vectors, feature_vector)
    modern_direction = personality_direction_evidence(feature) if feature_type == "性格" else None

    candidates = []

    # --------------------------------------------------------
    # 对所有句子评分
    # --------------------------------------------------------

    for i, score in enumerate(
        similarities
    ):

        text = sentences[i]["原文"]

        semantic_score = float(score)

        evidence_score = 0
        evidence_reasons = []
        penalty, penalty_reasons = context_penalty(text)

        # ----------------------------------------------------
        # 捕猎
        # ----------------------------------------------------

        if feature_type == "捕猎行为":

            (
                evidence_score,
                evidence_reasons
            ) = behavior_evidence(text)

        # ----------------------------------------------------
        # 亲人行为
        # ----------------------------------------------------

        elif feature_type == "亲人行为":

            (
                evidence_score,
                evidence_reasons
            ) = human_affection_evidence(text)

        # ----------------------------------------------------
        # 性格
        # ----------------------------------------------------

        # ----------------------------------------------------
        # 性格
        # ----------------------------------------------------

        elif feature_type == "性格":

            # 原有的亲人 / 驯熟证据继续保留
            (
                evidence_score,
                evidence_reasons
            ) = human_affection_evidence(text)

            # ------------------------------------------------
            # 现代猫咪的正负性格方向
            # ------------------------------------------------

            modern_positive = \
                modern_direction["positive_words"]

            modern_negative = \
                modern_direction["negative_words"]

            # ------------------------------------------------
            # 《猫苑》候选句子的正负性格方向
            # ------------------------------------------------

            candidate_direction = \
                personality_direction_evidence(text)

            candidate_positive = \
                candidate_direction["positive_words"]

            candidate_negative = \
                candidate_direction["negative_words"]

            # ------------------------------------------------
            # 正向性格匹配
            # ------------------------------------------------

            if (
                modern_positive
                and candidate_positive
            ):
                positive_bonus = min(
                    len(modern_positive),
                    len(candidate_positive)
                ) * 2.5

                evidence_score += positive_bonus

                evidence_reasons.append(
                    "正向性格匹配："
                    + "、".join(candidate_positive)
                )

            # ------------------------------------------------
            # 负向性格匹配
            # ------------------------------------------------

            if (
                modern_negative
                and candidate_negative
            ):
                negative_bonus = min(
                    len(modern_negative),
                    len(candidate_negative)
                ) * 3.5

                evidence_score += negative_bonus

                evidence_reasons.append(
                    "负向性格匹配："
                    + "、".join(candidate_negative)
                )

            # ------------------------------------------------
            # 性格方向冲突
            #
            # 例如：
            # 坏坏 = 亲人 + 爱挠人
            #
            # 候选 = 驯良、和柔、善媚
            #
            # 虽然语义上很像“亲人”，
            # 但是没有负向性格，保留该语境提醒。
            # ------------------------------------------------

            if (
                modern_negative
                and candidate_positive
                and not candidate_negative
            ):
                evidence_reasons.append(
                    "性格方向冲突："
                    "猫咪存在负向性格，"
                    "但《猫苑》候选只有正向性格描述"
                )

            # ------------------------------------------------
            # 反向冲突
            #
            # 如果现代猫明确温顺，
            # 《猫苑》却明确描述不驯、凶、咬人，
            # 也保留该语境提醒。
            # ------------------------------------------------

            if (
                modern_positive
                and not modern_negative
                and candidate_negative
            ):
                evidence_reasons.append(
                    "性格方向冲突："
                    "猫咪主要为正向性格，"
                    "但《猫苑》候选存在负向性格描述"
                )

        # ----------------------------------------------------
        # 其他
        # ----------------------------------------------------

        # ----------------------------------------------------
        # 最终分数
        # ----------------------------------------------------

        final_score = (

            semantic_score * 10

            + evidence_score

            + penalty

        )

        candidates.append({

            "编号":
                sentences[i]["编号"],

            "原文":
                text,

            "语义分数":
                semantic_score,

            "辅助证据":
                evidence_score,

            "语境调整":
                penalty,

            "最终分数":
                final_score,

            "判断理由":
                evidence_reasons +
                penalty_reasons

        })

    # 按句子去重，保留得分最高的版本；不再丢掉同篇的后续句子。
    best_by_text = {}
    for item in candidates:
        key = sentence_key(item["原文"])
        if key not in best_by_text or item["最终分数"] > best_by_text[key]["最终分数"]:
            best_by_text[key] = item
    return sorted(best_by_text.values(), key=lambda x: x["最终分数"], reverse=True)[:candidate_n]


def sentence_key(text):
    return re.sub(r"[\W_]+", "", str(text))


def usage_counts(cats):
    counts = Counter()
    for cat in cats:
        # 同一只猫重复保存的句子只计一次。
        counts.update({sentence_key(e.get("原文", e.get("猫苑原文", "")))
                       for e in cat.get("猫苑评价", [])} - {""})
    return counts


def select_candidates(features, pools, usage, identity="", score_margin=2.0):
    """只在距离该特征最优分不超过2分的候选中平衡全站使用次数。"""
    selected, used_ids, used_texts = [], set(), set()
    # 候选较少的特征优先，避免被其他特征抢占唯一合适原文。
    slots = []
    for index, (feature, pool) in enumerate(zip(features, pools)):
        if not pool:
            continue
        best = max(c["最终分数"] for c in pool)
        eligible = [c for c in pool if c["最终分数"] >= best - score_margin]
        slots.append((index, feature, eligible))
    for index, feature, pool in sorted(slots, key=lambda slot: (len(slot[2]), slot[0])):
        available = [c for c in pool if c["编号"] not in used_ids
                     and sentence_key(c["原文"]) not in used_texts]
        if not available:
            continue
        def rank(c):
            key = sentence_key(c["原文"])
            tie = hashlib.sha256((str(identity) + feature["特征"] + key).encode()).hexdigest()
            return (c["最终分数"] - 3.0 * usage[key], tie)
        chosen = dict(max(available, key=rank))
        key = sentence_key(chosen["原文"])
        chosen.update({"特征序号": index + 1, "特征类型": feature["类型"],
                       "现代特征": feature["特征"], "此前使用次数": usage[key]})
        used_ids.add(chosen["编号"])
        used_texts.add(key)
        usage[key] += 1
        selected.append(chosen)
    return sorted(selected, key=lambda c: c["特征序号"])


def match_all_features(features, usage=None, identity=""):
    if not features:
        return []
    vectors = encode_features([feature["特征"] for feature in features])
    pools = [get_candidates(feature["特征"], feature["类型"], candidate_n=60, feature_vector=vector)
             for feature, vector in zip(features, vectors)]
    return select_candidates(features, pools, usage if usage is not None else Counter(), identity)


def rematch_cats(cats):
    """统一重新分配，不使用旧结果累计次数；同一输入得到稳定结果。"""
    usage = Counter()
    for cat in sorted(cats, key=lambda c: (str(c.get("id", "")), c.get("名字", ""))):
        cat["猫苑评价"] = match_all_features(build_features(cat), usage,
                                            str(cat.get("id", cat.get("名字", ""))))
    return cats


# ============================================================
# 11. 网站调用接口
# ============================================================

def match_catyuan(cat, existing_cats=None):
    """
    给网站调用的《猫苑》匹配函数。

    输入：
        cat = 一只猫咪的信息字典

    输出：
        与这只猫咪现代特征对应的《猫苑》匹配结果
    """

    # 1. 根据猫咪资料生成现代特征
    features = build_features(cat)

    # 2. 进行全局语义匹配
    results = match_all_features(features, usage_counts(existing_cats or []),
                                 str(cat.get("id", cat.get("名字", ""))))

    return results


# ============================================================
# 12. 测试猫咪：杉菜
#
# 只有直接运行本文件时才执行下面的测试。
# 被 app.py 导入时不会自动执行。
# ============================================================

if __name__ == "__main__":

    cat = {

        "名字":
            "杉菜",

        "活动区域":
            "宿舍7栋",

        "毛色":
            "狸白",

        "体型":
            "胖嘟嘟",

        "性格":
            "亲人",

        "常见行为":
            "会帮人类赶走虫子和蝙蝠，给抱抱给摸摸，就是嘴巴有点臭",

        "发现地点":
            "宿舍楼下",

        "备注":
            ""

    }

    # ========================================================
    # 自动生成现代特征
    # ========================================================

    features = build_features(cat)

    print("\n")
    print("=" * 80)
    print("猫咪：", cat["名字"])
    print("=" * 80)

    print("\n自动生成的现代特征：")

    for i, feature in enumerate(
        features,
        1
    ):

        print(
            f"{i}. {feature}"
        )

    # ========================================================
    # 全局匹配
    # ========================================================

    final_results = match_all_features(
        features
    )

    # ========================================================
    # 输出最终结果
    # ========================================================

    print("\n")
    print("=" * 80)
    print("最终匹配结果")
    print("=" * 80)

    for result in final_results:

        print("\n")

        print(
            "现代特征序号：",
            result["特征序号"]
        )

        print(
            "类型：",
            result["特征类型"]
        )

        print(
            "现代特征：",
            result["现代特征"]
        )

        print(
            "《猫苑》编号：",
            result["编号"]
        )

        print(
            "语义分数：",
            round(
                result["语义分数"],
                4
            )
        )

        print(
            "辅助证据：",
            result["辅助证据"]
        )

        print(
            "语境调整：",
            result["语境调整"]
        )

        print(
            "最终分数：",
            round(
                result["最终分数"],
                4
            )
        )

        print(
            "判断理由：",
            "；".join(
                result["判断理由"]
            )
        )

        print(
            "《猫苑》原文：",
            result["原文"]
        )

    # ========================================================
    # 测试结束
    # ========================================================

    print("\n")
    print("=" * 80)
    print("测试结束")
    print("=" * 80)
