# افزونهٔ مرورگر «تابلو نرخ»

Manifest V3 — یک کد برای Chrome و Edge (Firefox و Safari هم از همین کد).

- دانلود نسخهٔ شخصی (با آدرس و توکن تابلوی هر حساب): پنل ← اشتراک عمومی ← تابلو نرخ ← «دانلود»
  (`/api/board/extension.zip` — `config.js` و `host_permissions` هنگام دانلود پر می‌شوند).
- نصب آزمایشی: zip را باز کنید ← `chrome://extensions` یا `edge://extensions` ← Developer mode ← Load unpacked.

## انتشار
- **Chrome Web Store:** https://chrome.google.com/webstore/devconsole (یک‌بار ۵ دلار) — همان zip را آپلود کنید.
- **Edge Add-ons:** https://partner.microsoft.com/dashboard/microsoftedge (رایگان) — همان zip.
- **Firefox (بعداً):** افزودن `browser_specific_settings.gecko.id` به manifest و `background.scripts` به‌جای `service_worker`.
- **Safari (بعداً، روی Mac):** `xcrun safari-web-extension-converter <پوشهٔ افزونه>` و ساخت در Xcode (عضویت Apple Developer).
