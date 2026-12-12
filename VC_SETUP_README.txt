KEO BOT + ASSISTANT VC MUSIC PLAYER UPDATE
==========================================

Is update ke baad jab bhi aap ya koi member group mein likhega:
- "yala song play kar do vc per"
- "keo vc par kesariya bajao"
- "play tum hi ho on vc"
- "vc par song skip kar do" / "vc par song stop kar do"
- Ya `/play yala`, `/pause`, `/resume`, `/skip`, `/stop`

toh Keo Bot aapki Assistant ID ko group ke Voice Chat mein join karake direct gaana play kar degi!

RAILWAY SETUP (Sirf 2 Variables Add Karein):
1. `STRING_SESSION` -> Apni secondary Assistant Telegram ID ka Pyrogram v2 String Session paste karein.
   (Note: Jab tak aap `STRING_SESSION` nahi dalenge tab tak bhi Keo Bot bilkul bina kisi error ke normal chalti rahegi.)
2. `YT_COOKIES` (Optional) -> Agar YouTube par "Sign in to confirm you're not a bot" error aaye, toh apne `cookies.txt` ka poora text `YT_COOKIES` variable mein paste kar dein (ya repo mein `cookies.txt` upload kar dein).

GROUP PERMISSIONS:
- Group mein pehle Voice Chat (VC) ON rakhein.
- Keo Bot ko group mein "Invite Users via Link" admin permission dein taaki agar Assistant ID group mein nahi hai toh Keo khud usko invite karke join kara le.
