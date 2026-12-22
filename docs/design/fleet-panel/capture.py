"""Open each fleet sketch in headless Chromium, press every control, check nothing overflows at 375 px and save
desktop (1440) and mobile (375) screenshots next to the sketches.

    uv run python -I docs/design/fleet-panel/capture.py
"""
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
OVERFLOW = """() => {
  const vw = document.documentElement.clientWidth, bad = [];
  if (document.documentElement.scrollWidth > vw) bad.push('page scrollWidth ' + document.documentElement.scrollWidth);
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (!r.width || getComputedStyle(el).visibility === 'hidden' || el.closest('[hidden]')) continue;
    if (r.right > vw + 0.5 || r.left < -0.5) bad.push((el.className || el.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
    if (el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).overflowX === 'visible' && el.clientWidth) bad.push('clipped text in ' + (el.className || el.tagName));
  }
  return bad;
}"""


def expect_toast(page, word):
    if word not in page.locator("#toast").inner_text():
        raise RuntimeError(f"no '{word}' answer line after the click")


def pick(page, index):
    """Option C on a phone shows the list or one machine; go back to the list first when a machine is open."""
    if page.locator("#back").is_visible():
        page.locator("#back").click()
    page.locator("[data-pick]").nth(index).click()


def press_everything(page, option):
    """Every proposed control once: autoscale switch and steppers, add, drain, snapshot, delete (and its confirm)."""
    if option == "c":
        page.locator("#tog").click()
    for key in ("on", "on", "min+", "min-", "max+", "max-"):
        page.locator(f'[data-auto="{key}"]').first.click()
    if option == "c" and page.locator("#back").is_visible():
        page.locator("#back").click()
    page.locator("#add").click()
    if option == "c":
        pick(page, 2)
    page.locator('[data-act="drain"]:not([disabled])').first.click()
    if option == "c":
        pick(page, 2)
    page.locator('[data-act="snapshot"]:not([disabled])').first.click()
    expect_toast(page, "snapshot")
    deletable = page.locator('[data-act="delete"]:not([disabled])')
    if option == "c":
        pick(page, 3)
        deletable = page.locator('[data-act="delete"]:not([disabled])')
    deletable.first.click()
    page.locator('[data-act="delete-no"]').click()
    deletable.first.click()
    page.locator('[data-act="delete-yes"]').click()
    expect_toast(page, "deleted")


def main():
    problems = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        for option in "abc":
            url = (HERE / f"option-{option}.html").as_uri()
            for label, size in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 375, "height": 812})):
                page = browser.new_page(viewport=size, has_touch=label == "mobile", device_scale_factor=1)
                page.goto(url)
                page.evaluate("document.fonts.ready")
                page.wait_for_function("['DM Sans', 'JetBrains Mono'].every(n => [...document.fonts].some(f => f.family === n && f.status === 'loaded'))")
                bad = page.evaluate(OVERFLOW)
                if option == "c" and label == "mobile":  # the phone starts on the list; tap in for the detail view
                    page.screenshot(path=HERE / f"option-{option}-{label}-list.png", full_page=True)
                    page.locator("[data-pick]").first.click()
                    bad += page.evaluate(OVERFLOW)
                page.screenshot(path=HERE / f"option-{option}-{label}.png", full_page=True)
                press_everything(page, option)
                bad += page.evaluate(OVERFLOW)
                if label == "mobile":
                    page.screenshot(path=HERE / f"option-{option}-mobile-after.png", full_page=True)
                if bad:
                    problems.append(f"option {option} {label}: {bad[:6]}")
                page.close()
        browser.close()
    for p in problems:
        print("PROBLEM", p)
    print("overflow check:", "FAILED" if problems else "clean at 1440 and 375, before and after pressing every control")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
