"""심사 PC에서 uv run --frozen start.py 로 실행합니다."""
import os

if __name__ == "__main__":
    # API 키가 없어도 모의 응답으로 전환하지 않습니다. 설정에서 No AI 또는 로컬 AI를 고릅니다.
    os.environ["LLM_MODE"] = "real"
    import uvicorn

    print("바른광고 AI    http://127.0.0.1:8765/")
    uvicorn.run("app.main:app", host="127.0.0.1", port=8765, access_log=False,
                proxy_headers=False, server_header=False, ws="none", limit_concurrency=48)
