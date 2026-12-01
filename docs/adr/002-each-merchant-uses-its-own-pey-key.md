# 002: Each merchant uses its own Pey key

Status: accepted (Nov 30, 2026)

Every merchant connects its own Pey API key and receives into its own account. AR2P never collects for anyone
else, and `bankAccountId` is never used. This follows the hackathon rule that a key may only charge its holder's
own account, and keeps AR2P from aggregating other businesses' payments. The platform's own key is used only for
the 0.01 MXN phone-verification push.
