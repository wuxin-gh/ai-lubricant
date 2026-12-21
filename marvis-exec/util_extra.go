package main

// maskSecret 打印配置时不回显完整密钥。
func maskSecret(s string) string {
	if s == "" {
		return "(未配置)"
	}
	if len(s) <= 10 {
		return "***"
	}
	return s[:6] + "…" + s[len(s)-4:]
}