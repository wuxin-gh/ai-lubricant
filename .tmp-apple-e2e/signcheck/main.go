package main

// 节点同款库调用验证：go-ios signing.SignWithFiles（nodes/ios/wdapipeline.go 用的
// 就是这个函数）。CLI 的 sign app 强制解析设备是 CLI 层限制，库调用不需要设备。
import (
	"fmt"
	"os"

	"github.com/danielpaulus/go-ios/ios/signing"
)

func main() {
	appPath := `C:\Users\Administrator\Downloads\go-ios-win\devicekit-ios-runner-0.0.18.ipa`
	p12Path := `D:\code\ai-lubricant\.tmp-apple-e2e\identity.p12`
	profilePath := `D:\code\ai-lubricant\.tmp-apple-e2e\profile.mobileprovision`
	outPath := `D:\code\ai-lubricant\.tmp-apple-e2e\wda-signed.ipa`
	bundleID := "com.devicecontrol.wda.ABRG5R7YHM"

	if len(os.Args) > 1 {
		appPath = os.Args[1]
	}
	if len(os.Args) > 2 {
		p12Path = os.Args[2]
	}
	if len(os.Args) > 3 {
		profilePath = os.Args[3]
	}
	if len(os.Args) > 4 {
		outPath = os.Args[4]
	}
	if len(os.Args) > 5 {
		bundleID = os.Args[5]
	}

	res, err := signing.SignWithFiles(signing.SignWithFilesOptions{
		AppPath:     appPath,
		OutputPath:  outPath,
		BundleID:    bundleID,
		P12Path:     p12Path,
		P12Password: "iPASide",
		ProfilePath: profilePath,
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "SIGN FAILED: %v\n", err)
		os.Exit(1)
	}
	info, err := os.Stat(res.OutputPath)
	if err == nil {
		fmt.Printf("SIGNED OK: %s (%d bytes), bundleID=%s\n", res.OutputPath, info.Size(), res.BundleID)
	} else {
		fmt.Printf("SIGNED OK: %s, bundleID=%s (stat err: %v)\n", res.OutputPath, res.BundleID, err)
	}
}
