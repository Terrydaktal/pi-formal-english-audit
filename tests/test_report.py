import asyncio
import json
import os
import threading
from http.server import ThreadingHTTPServer

import httpx
from playwright.sync_api import sync_playwright

from formal_english_audit.reports import server_class
from formal_english_audit.storage import create_run, list_messages, run_dir
from formal_english_audit.worker import work


def test_browser_filters_unicode_and_pagination(isolated, settings):
    source = isolated / "input.json"
    source.write_text(
        json.dumps(
            [
                {"text": "😀 The results shows.", "speaker": "alice"},
                {"text": "I can't attend.", "speaker": "bob"},
            ]
            + [{"text": f"Correct message {i}.", "speaker": "alice"} for i in range(29)]
        )
    )
    path = run_dir(create_run(source, settings)["run_id"])
    asyncio.run(work(path))
    server = ThreadingHTTPServer(("127.0.0.1", 0), server_class(path, "test-token"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/test-token/"
    try:
        assert httpx.get(url.replace("test-token", "bad-token")).status_code == 404
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=os.environ.get(
                    "FORMAL_ENGLISH_AUDIT_TEST_BROWSER", "/usr/bin/google-chrome-stable"
                ),
                headless=True,
            )
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            page.on("pageerror", lambda error: errors.append(error))
            page.goto(url)
            page.get_by_text("1–25 of 31", exact=True).wait_for()
            page.get_by_text("Style policy and reference coverage", exact=True).click()
            page.locator("#coverage").get_by_text(
                "Policy en-GB-formal v2.1.0. Oxford comma: either.", exact=True
            ).wait_for()
            assert (
                "The Cambridge Grammar of the English Language"
                in page.locator("#coverage").inner_text()
            )
            assert (
                "Full book texts have not been supplied." in page.locator("#coverage").inner_text()
            )
            assert page.locator("article").count() == 25
            assert page.locator("mark").first.text_content() == "shows"
            page.get_by_role("button", name="Next", exact=True).click()
            page.get_by_text("26–31 of 31", exact=True).wait_for()
            assert page.locator("article").count() == 6
            page.get_by_label("Speaker", exact=True).select_option("bob")
            page.get_by_role("button", name="Apply filters").click()
            page.get_by_text("1–1 of 1", exact=True).wait_for()
            assert "I cannot attend." in page.locator("article").inner_text()
            page.get_by_label("Violation class").select_option("house_style")
            page.get_by_role("button", name="Apply filters").click()
            page.get_by_text("No matching messages", exact=True).wait_for()
            assert not errors
            page.screenshot(path=str(isolated / "report.png"), full_page=True)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_100000_messages_are_preserved_and_paginated(isolated, settings):
    source = isolated / "large.jsonl"
    with source.open("w") as stream:
        for i in range(100000):
            stream.write(
                json.dumps({"id": str(i), "speaker": "alice", "text": "A valid sentence."}) + "\n"
            )
    result = create_run(source, settings)
    path = run_dir(result["run_id"])
    page = list_messages(path, limit=25, offset=99975)
    assert page["total"] == 100000 and len(page["items"]) == 25
    assert page["items"][-1]["message_id"] == "99999"
