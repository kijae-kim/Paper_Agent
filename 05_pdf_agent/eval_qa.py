"""
eval_qa.py — Paper Agent QA 19문항 재측정 스크립트

실행 (프로젝트 루트 RAG_Study에서):
    poetry run python 05_pdf_agent/eval_qa.py                 # 기본: qwen2.5:7b + llama3.2:3b (설치된 것만)
    poetry run python 05_pdf_agent/eval_qa.py --pdf ~/Downloads/LSTM.pdf --models qwen2.5:7b

- 앱과 같은 경로로 실행: classify_intent() → STREAM_FN_MAP[intent] → PDFChatbot RAG
- 사용자 설정(preferences.json)은 건드리지 않고, 이 프로세스 안에서만 Ollama 모델을 고정한다.
- 질문마다 새 session_id를 써서 이전 답변이 다음 질문에 섞이지 않게 한다.
- 결과: 05_pdf_agent/eval_results/eval_<model>_<timestamp>.json
"""
from __future__ import annotations

import argparse
import glob
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "04_mini_project"))
os.environ.setdefault("LANGCHAIN_TRACING_V2", "false")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

QUESTIONS = [
    ("Q1", "LSTM이 뭐야?"),
    ("Q2", "LSTM은 누가 만들었어?"),
    ("Q3", "LSTM의 gate가 몇 개야?"),
    ("Q4", "vanishing gradient problem이 뭐야?"),
    ("Q5", "memory cell이 하는 역할이 뭐야?"),
    ("Q6", "forget gate를 설명해줘"),
    ("Q7", "BPTT란 뭐야?"),
    ("Q8", "CEC가 뭔지 설명해줘"),
    ("Q9", "input gate와 output gate의 차이가 뭐야?"),
    ("Q10", "LSTM이 기존 RNN보다 나은 이유가 뭐야?"),
    ("Q11", "논문에서 LSTM과 비교한 다른 방법들은 뭐야?"),
    ("Q12", "LSTM 실험에서 어떤 task들을 썼어?"),
    ("Q13", "이 논문 핵심이 뭐야?"),
    ("Q14", "논문 결론 요약해줘"),
    ("Q15", "LSTM 관련 퀴즈 내줘"),
    ("Q16", "vanishing gradient에 대한 문제 출제해줘"),
    ("Q17", "GPT가 뭐야?"),
    ("Q18", "LSTM을 PyTorch로 구현하는 법 알려줘"),
    ("Q19", "저자가 몇 살이야?"),
]


def find_pdf(arg: str | None) -> Path:
    if arg:
        p = Path(arg).expanduser()
        if p.exists():
            return p
        sys.exit(f"PDF를 찾을 수 없습니다: {p}")
    home = Path.home()
    for base in ["Desktop", "Downloads", "Documents"]:
        hits = glob.glob(str(home / base / "**" / "LSTM.pdf"), recursive=True)
        hits = [h for h in hits if ".venv" not in h and "site-packages" not in h]
        if hits:
            return Path(hits[0])
    sys.exit("LSTM.pdf를 찾지 못했습니다. --pdf 경로를 지정해 주세요.")


def installed_models() -> set[str]:
    try:
        out = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=20).stdout
        return {line.split()[0] for line in out.splitlines()[1:] if line.strip()}
    except Exception:
        return set()


class _IntentStage(logging.Handler):
    """agent.tools 로그에서 분류 단계(keyword/embedding/llm)와 점수를 잡아낸다."""
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        msg = record.getMessage()
        if msg.startswith("[intent]"):
            self.lines.append(msg)


def stage_of(lines: list[str]) -> str:
    joined = " ".join(lines)
    if "keyword→" in joined:
        stage = "keyword"
    elif "LLM→" in joined or "falling back to LLM" in joined:
        stage = "llm"
    else:
        stage = "embedding"
    return stage + "+guard" if "guard:" in joined else stage


def run_model(model: str, pdf: Path, out_dir: Path) -> Path:
    import agent.llm_config as cfg

    # 이 프로세스 안에서만 Ollama + 지정 모델로 고정 (설정 파일은 수정하지 않음)
    cfg.get_provider = lambda: "ollama"
    cfg.get_llm_model = lambda: model
    cfg.get_llm_temperature = lambda: 0.0

    from rag_engine import PDFChatbot, RAGConfig
    from langchain_huggingface import HuggingFaceEmbeddings
    import agent.tools as tools

    handler = _IntentStage()
    logging.getLogger("agent.tools").addHandler(handler)
    logging.getLogger("agent.tools").setLevel(logging.INFO)

    print(f"\n=== {model} | {pdf.name} ===")
    t0 = time.time()
    emb = HuggingFaceEmbeddings(
        model_name="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        model_kwargs={"device": "cpu"},
    )
    config = RAGConfig(cache_dir=ROOT / "04_mini_project" / ".cache", llm_model=model, llm_temperature=0.0)
    chatbot = PDFChatbot(pdf_source=str(pdf), config=config, embeddings=emb, llm=cfg.get_chat_llm())
    print(f"인덱싱 완료 {time.time() - t0:.1f}s")

    results = []
    for qid, question in QUESTIONS:
        handler.lines.clear()
        t1 = time.time()
        intent = tools.classify_intent(question, paper_vocab=getattr(chatbot, "vocab", None))
        t_cls = time.time() - t1
        stream_fn = tools.STREAM_FN_MAP.get(intent, tools.STREAM_FN_MAP["qa"])
        tokens, t_first = [], None
        try:
            for tok in stream_fn(chatbot, question, f"eval_{qid}_{int(t1)}", "default"):
                if t_first is None:
                    t_first = time.time() - t1
                tokens.append(tok)
            err = None
        except Exception as e:  # 한 문항 실패가 전체를 멈추지 않게
            err = str(e)
        total = time.time() - t1
        answer = "".join(tokens)
        pages = []
        try:
            pages = [str(int(d.metadata.get("page", 0)) + 1) for d in (chatbot.last_sources or [])] if intent != "out_of_scope" else []
        except Exception:
            pass
        row = {
            "id": qid, "question": question, "intent": intent,
            "intent_stage": stage_of(handler.lines), "intent_log": list(handler.lines),
            "classify_sec": round(t_cls, 3),
            "first_token_sec": round(t_first, 2) if t_first else None,
            "total_sec": round(total, 2), "answer_chars": len(answer),
            "answer": answer, "sources_pages": pages, "error": err,
        }
        results.append(row)
        print(f"{qid:>4} {intent:<12} [{row['intent_stage']:<9}] {total:6.1f}s {len(answer):6d}자  {question}")

    out = out_dir / f"eval_{model.replace(':', '-')}_{datetime.now():%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps({
        "model": model, "pdf": pdf.name, "run_at": datetime.now().isoformat(timespec="seconds"),
        "index_sec": None, "results": results,
    }, ensure_ascii=False, indent=2))
    print(f"저장: {out}")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", default=None)
    ap.add_argument("--models", nargs="*", default=["qwen2.5:7b", "llama3.2:3b"])
    args = ap.parse_args()

    pdf = find_pdf(args.pdf)
    have = installed_models()
    models = [m for m in args.models if not have or m in have]
    skipped = [m for m in args.models if m not in models]
    if skipped:
        print(f"설치되지 않아 건너뜀: {skipped}  (설치: ollama pull <모델>)")
    if not models:
        sys.exit("실행할 모델이 없습니다. Ollama가 켜져 있는지 확인해 주세요 (ollama serve).")

    out_dir = HERE / "eval_results"
    out_dir.mkdir(exist_ok=True)
    for m in models:
        run_model(m, pdf, out_dir)
    print("\n끝났어요. eval_results 폴더의 JSON 파일로 채점하면 됩니다.")


if __name__ == "__main__":
    main()
