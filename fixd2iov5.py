import json
import os
import sys
import time
from typing import Optional

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.action_chains import ActionChains
from selenium.common.exceptions import TimeoutException, WebDriverException
from webdriver_manager.chrome import ChromeDriverManager
from google import genai
from google.genai import types


CRAFT_TYPES = ("Caster", "Safety", "Blood", "Hit Power")
ITEM_TYPES = ("Ring", "Amulet", "Gloves", "Boots")
MAX_ITEMS_PER_RUN = 10


def get_ai_crafted_item_urls(raw_items_data):
    """Return URLs that appear to be crafted items; category correctness is checked later."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("找不到 GEMINI_API_KEY 環境變數。")

    client = genai.Client(api_key=api_key)
    prompt = f"""
You are filtering a Diablo 2 Resurrected diablo2.io trade overview.
Return ONLY URLs that are likely to be crafted items (not merely rare/magic/unique items).

Keep crafted Blood, Caster, Safety, and Hit Power rings, amulets, gloves, and boots,
including items whose current title is wrong or generic. Item stats may indicate a craft:
- Caster: mana regeneration and/or increased maximum mana.
- Blood: life leech, replenish life, or other Blood-craft signature.
- Safety: physical damage reduced and/or magic damage reduced.
- Hit Power: chance to cast Frost Nova when struck and/or knockback.
Do not require the current title to be correct. The page details will be checked again.
Exclude bases, uniques, sets, runewords, charms, jewels, and ordinary rare/magic items.
If uncertain, exclude the item. Return no more than {MAX_ITEMS_PER_RUN} URLs.

Input JSON:
{json.dumps(raw_items_data, ensure_ascii=False)}

Respond with a JSON array of URL strings only.
"""
    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    parsed = json.loads((response.text or "").strip())
    if not isinstance(parsed, list):
        raise ValueError("Gemini 回傳格式不是 JSON URL 陣列。")
    allowed = {item["url"] for item in raw_items_data}
    # Keep only URLs actually collected from the overview page.
    return [url for url in parsed if isinstance(url, str) and url in allowed][:MAX_ITEMS_PER_RUN]


def analyze_craft_type_by_stats(page_text: str) -> Optional[str]:
    """Infer craft family from item stats; order avoids weaker overlapping signals."""
    t = page_text.lower()
    if "frost nova" in t or "knockback" in t:
        return "Hit Power"
    if "damage reduced by" in t and ("magic damage reduced" in t or "magic damage" in t):
        return "Safety"
    if "regenerate mana" in t or "mana regenerate" in t:
        return "Caster"
    if "life stolen per hit" in t or "life leech" in t or "replenish life" in t:
        return "Blood"
    return None


def determine_base_item_type(page_text: str, current_title: str) -> Optional[str]:
    combined = (page_text + " " + current_title).lower()
    # More specific terms first to avoid matching unrelated words.
    if any(word in combined for word in ("boot", "greaves", "sabatons")):
        return "Boots"
    if any(word in combined for word in ("glove", "bracer", "gauntlet", "vambrace")):
        return "Gloves"
    if "amulet" in combined:
        return "Amulet"
    if "ring" in combined:
        return "Ring"
    return None


def collect_trade_urls(driver):
    raw_items_data = []
    seen_urls = set()
    for element in driver.find_elements(By.TAG_NAME, "a"):
        try:
            href = element.get_attribute("href")
            if href and "/trade/" in href and "-t" in href and href not in seen_urls:
                seen_urls.add(href)
                try:
                    parent = element.find_element(
                        By.XPATH,
                        "./ancestor::*[contains(@class, 'row') or contains(@class, 'block')][1]",
                    )
                    display_text = parent.text.strip()
                except Exception:
                    display_text = element.text.strip()
                raw_items_data.append({
                    "url": href,
                    "display_text_on_first_page": display_text,
                })
        except WebDriverException:
            continue
    return raw_items_data


def click_visible_text(driver, wait, label: str, timeout: int = 5) -> bool:
    """Click a visible element by exact/contained text, trying common tab/button elements."""
    xpath = (
        "//*[self::button or self::a or self::li or self::label or "
        "self::div or self::span]"
        "[normalize-space(translate(., 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', "
        "'abcdefghijklmnopqrstuvwxyz'))="
        f"'{label.lower()}']"
    )
    deadline = time.time() + timeout
    while time.time() < deadline:
        candidates = driver.find_elements(By.XPATH, xpath)
        for element in candidates:
            try:
                if element.is_displayed() and element.is_enabled():
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'});", element
                    )
                    try:
                        element.click()
                    except WebDriverException:
                        driver.execute_script("arguments[0].click();", element)
                    return True
            except WebDriverException:
                continue
        time.sleep(0.25)
    return False


def select_craft_category(driver, wait, item_type: str) -> bool:
    """
    Select the diablo2.io category path Misc -> Craft <item type>.
    Does not submit the form; user reviews and submits manually.
    """
    if not click_visible_text(driver, wait, "Misc", timeout=6):
        print("[-] 找不到或無法點擊 Misc 分類。")
        return False
    time.sleep(0.8)

    target_tab = f"Craft {item_type}"
    if not click_visible_text(driver, wait, target_tab, timeout=6):
        print(f"[-] 已開啟 Misc，但找不到 {target_tab} 分類。")
        return False

    time.sleep(0.8)
    print(f"[✓] 已選擇分類路徑：Misc -> {target_tab}")
    return True


def open_edit_form(driver, actions):
    edit_candidates = driver.find_elements(
        By.XPATH,
        "//a[contains(@href, 'mode=edit') or contains(@title, 'Edit') "
        "or contains(@href, 'edit=')]",
    )
    for edit_icon in edit_candidates:
        try:
            if edit_icon.is_displayed():
                actions.move_to_element(edit_icon).perform()
                time.sleep(0.25)
                try:
                    edit_icon.click()
                except WebDriverException:
                    driver.execute_script("arguments[0].click();", edit_icon)
                return True
        except WebDriverException:
            continue
    return False


def automate_diablo2io_craft_category_v5():
    options = webdriver.ChromeOptions()
    options.add_experimental_option("detach", True)

    script_dir = os.path.dirname(os.path.abspath(__file__))
    profile_path = os.path.join(script_dir, "d2io_automation_profile")
    options.add_argument(f"--user-data-dir={profile_path}")
    options.add_argument("--start-maximized")

    driver = webdriver.Chrome(
        service=Service(ChromeDriverManager().install()), options=options
    )
    wait = WebDriverWait(driver, 12)
    actions = ActionChains(driver)

    print("[!] 正在開啟 diablo2.io 登入頁面...")
    driver.get("https://diablo2.io")
    print("\n========================================================")
    print("[提示] 請先登入，並手動前往可看見完整商品清單的交易總覽頁面。")
    print("========================================================\n")
    input("[?] 商品列表完全載入後，按 ENTER 開始掃描...")

    raw_items_data = collect_trade_urls(driver)
    if not raw_items_data:
        print("[-] 總覽頁找不到符合格式的交易連結。")
        return

    print(f"[!] 已收集 {len(raw_items_data)} 筆交易連結，交由 Gemini 篩選可能的手工藝品...")
    try:
        target_trade_urls = get_ai_crafted_item_urls(raw_items_data)
    except Exception as exc:
        print(f"[-] Gemini 篩選失敗，為避免誤改分類，本次停止：{exc}")
        return

    if not target_trade_urls:
        print("[✓] 沒有找到需要檢查的手工藝品。")
        return

    print(f"[✓] 找到 {len(target_trade_urls)} 筆候選商品，開始逐筆確認 craft 類型與物品種類。")

    for index, item_url in enumerate(target_trade_urls, 1):
        print(f"\n[處理中] ({index}/{len(target_trade_urls)}) {item_url}")
        driver.get(item_url)
        time.sleep(1.5)

        try:
            page_text = driver.find_element(By.TAG_NAME, "body").text
            try:
                current_title = driver.find_element(By.TAG_NAME, "h1").text
            except WebDriverException:
                current_title = ""

            craft_type = analyze_craft_type_by_stats(page_text)
            item_type = determine_base_item_type(page_text, current_title)
            if not craft_type or not item_type:
                print(
                    f"[-] 內頁複查無法確認 craft/item type "
                    f"(craft={craft_type}, item={item_type})，安全跳過。"
                )
                continue

            target_category = f"Craft {item_type}"
            print(f"[✓] 內頁辨識：{craft_type} {item_type}；目標分類：Misc -> {target_category}")

            if not open_edit_form(driver, actions):
                print("[-] 找不到 Edit 按鈕。請手動開啟該商品的 Edit 表單。")
                input("[?] Edit 表單開啟後按 ENTER 繼續；輸入 Ctrl+C 可中止...")
            else:
                try:
                    wait.until(
                        lambda d: "edit" in d.current_url.lower()
                        or bool(d.find_elements(By.NAME, "subject"))
                    )
                except TimeoutException:
                    print("[!] 尚未確認進入 Edit 表單，請檢查瀏覽器。")

            # Keep title unchanged. This version only changes the category selection.
            try:
                wait.until(EC.presence_of_element_located((By.NAME, "subject")))
            except TimeoutException:
                print("[-] Edit 表單未出現 subject 欄位；請手動檢查頁面。")
                input("[?] 手動處理完成後按 ENTER 前往下一筆...")
                continue

            if not select_craft_category(driver, wait, item_type):
                print("[!] 分類未能自動選取；不會提交表單。")
                input("[?] 請手動選擇 Misc -> " + target_category + "，完成後按 ENTER...")
            else:
                print("========================================================")
                print(f"【待確認】已選擇分類：Misc -> {target_category}")
                print(f"商品標題保持不變；辨識結果：{craft_type} {item_type}")
                print("👉 請確認分類正確，再手動點擊網頁上的 Submit。")
                print("========================================================")
                input("[?] Submit 並等待頁面儲存完成後，按 ENTER 處理下一筆...")

        except KeyboardInterrupt:
            print("\n[!] 使用者中止。")
            break
        except Exception as exc:
            print(f"[-] 處理商品時發生異常：{exc}")
            input("[?] 請手動檢查/處理，完成後按 ENTER 繼續...")

    print("\n[✓] 本輪 craft category 檢查完成。")


if __name__ == "__main__":
    automate_diablo2io_craft_category_v5()
