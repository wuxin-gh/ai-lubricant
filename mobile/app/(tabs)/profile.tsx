import * as Clipboard from 'expo-clipboard';
import { useFocusEffect, useRouter } from 'expo-router';
import React, { useCallback, useEffect, useState } from 'react';
import { ActivityIndicator, Alert, AppState, Image, Linking, Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { resolveAssetUrl } from '@/api/client';
import { checkAppUpdate, checkOta, currentOtaId, downloadAndApplyOta, installedAppVersion } from '@/updates/useOtaUpdate';
import { useAuth } from '@/auth/AuthContext';
import { Icons } from '@/components/Icons';
import { BigTitle, Card, GlassTop, MonkeyLogo, Row, Toast } from '@/components/ui';
import { ACCENTS, ACCENT_KEYS, spacing, useTheme, useThemePrefs, type Theme, type ThemeMode } from '@/theme';


const THEME_OPTIONS: { k: ThemeMode; label: string }[] = [
  { k: 'system', label: '跟随系统' },
  { k: 'light', label: '浅色' },
  { k: 'dark', label: '深色' },
];

function Appearance({ t }: { t: Theme }) {
  const { mode, accent, setMode, setAccent } = useThemePrefs();
  return (
    <Card style={{ padding: 16 }}>
      <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.5, marginBottom: 12 }}>外观</Text>

      <Text style={{ fontSize: 13.5, fontWeight: '600', color: t.tx, marginBottom: 9 }}>主题</Text>
      <View style={{ flexDirection: 'row', backgroundColor: t.bg3, borderRadius: 12, padding: 3 }}>
        {THEME_OPTIONS.map((o) => {
          const on = mode === o.k;
          return (
            <Pressable key={o.k} onPress={() => setMode(o.k)} style={[{ flex: 1, height: 34, borderRadius: 9, alignItems: 'center', justifyContent: 'center', backgroundColor: on ? t.bg2 : 'transparent' }, on && t.shCard]}>
              <Text style={{ fontSize: 13, fontWeight: on ? '700' : '500', color: on ? t.tx : t.tx2 }}>{o.label}</Text>
            </Pressable>
          );
        })}
      </View>

      <Text style={{ fontSize: 13.5, fontWeight: '600', color: t.tx, marginTop: 16, marginBottom: 11 }}>点缀色</Text>
      <View style={{ flexDirection: 'row', gap: 16 }}>
        {ACCENT_KEYS.map((k) => {
          const a = ACCENTS[k];
          const on = accent === k;
          return (
            <Pressable key={k} onPress={() => setAccent(k)} style={{ width: 40, height: 40, borderRadius: 99, alignItems: 'center', justifyContent: 'center', borderWidth: on ? 2 : 0, borderColor: a.fill }}>
              <View style={{ width: on ? 30 : 38, height: on ? 30 : 38, borderRadius: 99, backgroundColor: a.fill, alignItems: 'center', justifyContent: 'center' }}>
                {on ? <Icons.check size={16} color={a.ink} sw={2.8} /> : null}
              </View>
            </Pressable>
          );
        })}
      </View>
    </Card>
  );
}

// 产品相关入口（Ai Lubricant 智能开发平台）
const ABOUT_LINKS: { icon: string; label: string; sub: string; url: string }[] = [];

function About({ t }: { t: Theme }) {
  // 应用版本 = 原生安装包版本（来自安装包，与 OTA 无关）。对用户只有「版本」一个概念。
  const appVersion = installedAppVersion();
  // OTA 版本号(更新 id 短码)作为构建标识附在版本后面，便于排查当前跑的是哪一份。
  const otaId = currentOtaId();
  const verLine = `v${appVersion}${otaId ? ` · ${otaId.slice(0, 7)}` : ''}`;
  const open = (url: string) => { void Linking.openURL(url).catch(() => undefined); };
  const [otaBusy, setOtaBusy] = useState<null | 'checking' | 'downloading'>(null);

  const applyOtaNow = useCallback(() => {
    setOtaBusy('downloading');
    void downloadAndApplyOta().catch(() => {
      setOtaBusy(null);
      Alert.alert('更新失败', '下载失败，请检查网络后重试。');
    });
  }, []);

  // 统一的检查更新：先看有没有新的原生版本（新安装包）→ 引导去装；否则再看 OTA → 直接更新。
  const onCheck = useCallback(async () => {
    if (otaBusy) return;
    setOtaBusy('checking');
    // 1) 新的原生版本（新安装包）优先 —— OTA 推不动原生，必须装新包
    const app = await checkAppUpdate();
    if (app) {
      setOtaBusy(null);
      Alert.alert('发现新版本', `新版本 v${app.version} 可用，需前往下载安装新版本。`, [
        { text: '稍后', style: 'cancel' },
        { text: '去更新', onPress: () => { if (app.url) open(app.url); } },
      ]);
      return;
    }
    // 2) 原生已是最新 → 看 OTA（对用户就是「更新」，不提热更新）
    const r = await checkOta();
    setOtaBusy(null);
    if (r.status === 'disabled') { Alert.alert('检查更新', '开发模式下不可用，正式包才会检查更新。'); return; }
    // error（OTA 服务未上线/网络异常，拿不到有效数据）视为已是最新，不向用户报错
    if (r.status === 'error' || r.status === 'none') { Alert.alert('已是最新', `当前已是最新版本 ${verLine}。`); return; }
    Alert.alert('发现新版本', '有新版本可用，是否立即更新？\n（更新后将自动重启）', [
      { text: '取消', style: 'cancel' },
      { text: '立即更新', onPress: applyOtaNow },
    ]);
  }, [otaBusy, applyOtaNow, verLine]);
  return (
    <Card style={{ padding: 16 }}>
      <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.5, marginBottom: 13 }}>关于</Text>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12 }}>
        <View style={[{ width: 46, height: 46, borderRadius: 13, alignItems: 'center', justifyContent: 'center', backgroundColor: t.dark ? t.bg3 : '#fff' }, t.shCard]}>
          <MonkeyLogo size={36} />
        </View>
        <View style={{ flex: 1, minWidth: 0 }}>
          <Text style={{ fontSize: 16, fontWeight: '800', color: t.tx }}>Ai Lubricant</Text>
          <Text style={{ fontSize: 12.5, color: t.tx3, marginTop: 2 }}>智能开发平台</Text>
        </View>
      </View>
      <View style={{ marginTop: 14, borderTopWidth: StyleSheet.hairlineWidth, borderColor: t.line }}>
        {ABOUT_LINKS.map((l, i) => {
          const I = Icons[l.icon] ?? Icons.globe;
          return (
            <Pressable key={l.url} onPress={() => open(l.url)} style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 12, borderTopWidth: i === 0 ? 0 : StyleSheet.hairlineWidth, borderColor: t.line }, pressed && { opacity: 0.55 }]}>
              <I size={18} color={t.tx2} sw={1.8} />
              <View style={{ flex: 1, minWidth: 0 }}>
                <Text style={{ fontSize: 14.5, color: t.tx, fontWeight: '500' }}>{l.label}</Text>
                <Text numberOfLines={1} style={{ fontSize: 11.5, color: t.tx3, fontFamily: 'monospace', marginTop: 1 }}>{l.sub}</Text>
              </View>
              <Icons.arrowRight size={15} color={t.tx3} sw={2} style={{ transform: [{ rotate: '-45deg' }] }} />
            </Pressable>
          );
        })}
        <Pressable onPress={onCheck} disabled={!!otaBusy} style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingVertical: 12, borderTopWidth: StyleSheet.hairlineWidth, borderColor: t.line }, pressed && { opacity: 0.55 }]}>
          <Icons.refresh size={18} color={t.tx2} sw={1.8} />
          <View style={{ flex: 1, minWidth: 0 }}>
            <Text style={{ fontSize: 14.5, color: t.tx, fontWeight: '500' }}>检查更新</Text>
            <Text numberOfLines={1} style={{ fontSize: 11.5, color: t.tx3, marginTop: 1 }}>
              {otaBusy === 'checking' ? '正在检查…' : otaBusy === 'downloading' ? '正在下载更新…' : `当前版本 ${verLine}`}
            </Text>
          </View>
          {otaBusy ? <ActivityIndicator size="small" color={t.tx3} /> : <Icons.arrowRight size={15} color={t.tx3} sw={2} />}
        </Pressable>
      </View>
    </Card>
  );
}

function maskUserId(id: string): string {
  const v = id.trim();
  if (v.length <= 16) return v;
  return `${v.slice(0, 8)}...${v.slice(-6)}`;
}

export default function ProfileScreen() {
  const t = useTheme();
  const router = useRouter();
  const insets = useSafeAreaInsets();
  const { user, isAdmin, logout, refreshUser, setMode } = useAuth();
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [collapsed, setCollapsed] = useState(false);
  const [avatarBroken, setAvatarBroken] = useState(false);

  useFocusEffect(
    useCallback(() => {
      let active = true;
      refreshUser().catch(() => undefined).finally(() => { if (active) setBusy(false); });
      return () => { active = false; };
    }, [refreshUser]),
  );

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast(null), 1900);
  }, []);

  const copy = useCallback(async (text: string, msg: string) => {
    await Clipboard.setStringAsync(text);
    showToast(msg);
  }, [showToast]);

  const onLogout = () => {
    Alert.alert('退出登录', '确定要退出当前账号吗？', [
      { text: '取消', style: 'cancel' },
      // 退出后导航交给根布局鉴权守卫（authenticated 变 false 自动回登录页），避免二次跳转/卸载后 setState
      { text: '退出', style: 'destructive', onPress: async () => { setBusy(true); await logout(); } },
    ]);
  };

  const name = user?.name || user?.username || user?.email || '用户';
  const email = user?.email || '';
  const avatarUrl = resolveAssetUrl(user?.avatar_url || user?.avatar);
  useEffect(() => { setAvatarBroken(false); }, [avatarUrl]);
  useEffect(() => {
    if (email) return;
    const sub = AppState.addEventListener('change', (state) => {
      if (state === 'active') refreshUser().catch(() => undefined);
    });
    return () => sub.remove();
  }, [email, refreshUser]);

  return (
    <View style={{ flex: 1, backgroundColor: t.bg }}>
      <ScrollView
        contentContainerStyle={{ paddingTop: insets.top + 8, paddingBottom: insets.bottom + 116 }}
        onScroll={(e) => { const y = e.nativeEvent.contentOffset.y; setCollapsed((c) => (c !== y > 26 ? y > 26 : c)); }}
        scrollEventThrottle={16}
      >
        <BigTitle title="我的" />

        <View style={{ paddingHorizontal: spacing.pad, paddingTop: 12, gap: spacing.gap }}>
          {/* identity */}
          <Card style={{ padding: 16, flexDirection: 'row', alignItems: 'center', gap: 14 }}>
            <View style={[{ width: 60, height: 60, borderRadius: 18, alignItems: 'center', justifyContent: 'center', overflow: 'hidden', backgroundColor: avatarUrl && !avatarBroken ? t.ac : t.dark ? t.bg3 : '#fff' }, t.shCard]}>
              {avatarUrl && !avatarBroken
                ? <Image source={{ uri: avatarUrl }} onError={() => setAvatarBroken(true)} style={{ width: 60, height: 60, borderRadius: 18 }} />
                : <MonkeyLogo size={52} />}
            </View>
            <View style={{ flex: 1, minWidth: 0 }}>
              <Text numberOfLines={1} style={{ fontSize: 18, fontWeight: '800', color: t.tx }}>{name}</Text>
              <View style={{ marginTop: 7, gap: 5 }}>
                <View style={{ flexDirection: 'row', alignItems: 'center', gap: 7, minWidth: 0 }}>
                  <Icons.mail size={13} color={t.tx3} sw={1.8} />
                  <Text numberOfLines={1} style={{ flex: 1, minWidth: 0, fontSize: 12.5, color: t.tx3, fontWeight: '500' }}>{email || '未绑定邮箱'}</Text>
                </View>
                {user?.id ? (
                  <Pressable onPress={() => copy(user.id!, '用户 ID 已复制')} style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', gap: 7, alignSelf: 'flex-start' }, pressed && { opacity: 0.55 }]}>
                    <Icons.copy size={13} color={t.tx3} sw={1.8} />
                    <Text style={{ fontSize: 12.5, color: t.tx3, fontFamily: 'monospace' }}>{maskUserId(user.id)}</Text>
                  </Pressable>
                ) : null}
              </View>
            </View>
          </Card>

          {/* 代码仓库与模型管理入口 */}
          <Card style={{ paddingTop: 14, paddingBottom: 2 }}>
            <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.5, paddingHorizontal: 16, marginBottom: 2 }}>集成</Text>
            <Row icon="git" label="Git 账号" value="绑定代码仓库凭证" onPress={() => router.push('/git-identities')} />
            <Row icon="cube" label="工具与配置" value="内置工具与个人 MCP 服务" divider onPress={() => router.push('/resources' as never)} />
          </Card>

          {/* 外观：主题 + 点缀色 */}
          <Appearance t={t} />

          {/* 关于：产品信息 + 官网/文档/开源仓库 */}
          <About t={t} />

          {/* 管理入口只对 role=admin 显示；后端仍会对每个管理接口做最终权限校验。 */}
          {isAdmin ? (
            <Pressable
              onPress={() => { setMode('admin'); router.replace('/management' as never); }}
              style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 9, paddingVertical: 15, borderRadius: 18, backgroundColor: t.ac }, t.shCard, pressed && { opacity: 0.7 }]}
            >
              <Icons.crown size={19} color={t.acTx} sw={1.9} />
              <Text style={{ color: t.acTx, fontSize: 15.5, fontWeight: '700' }}>切换到管理端</Text>
            </Pressable>
          ) : null}

          {/* logout */}
          <Pressable onPress={onLogout} disabled={busy} style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 9, paddingVertical: 15, borderRadius: 18, backgroundColor: t.bg2 }, t.shCard, pressed && { opacity: 0.7 }]}>
            <Icons.logout size={19} color={t.red} sw={1.9} />
            <Text style={{ color: t.red, fontSize: 15.5, fontWeight: '600' }}>退出登录</Text>
          </Pressable>

          <Text style={{ textAlign: 'center', color: t.tx3, fontSize: 12, marginTop: 4 }}>Building with Ai Lubricant</Text>
        </View>
      </ScrollView>

      <GlassTop title="我的" collapsed={collapsed} />
      {toast ? <Toast text={toast} bottom={insets.bottom + 116} /> : null}
    </View>
  );
}
