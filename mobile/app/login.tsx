/**
 * 登录页（精简版）。
 *
 * 只保留最基本的三项：服务器域名、账号、密码。移除了 Apple / 手机号 / 抖音 /
 * GitHub 等第三方登录、协议勾选与隐藏的服务器设置入口——私有化部署只需要
 * 「填域名 + 账号密码」即可登录。
 */
import { StatusBar } from 'expo-status-bar';
import React, { useState } from 'react';
import { ActivityIndicator, KeyboardAvoidingView, Platform, Pressable, ScrollView, Text, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import Svg, { Circle, Defs, LinearGradient as SvgLinearGradient, Rect, Stop } from 'react-native-svg';
import { ApiError, DEFAULT_BASE_URL } from '@/api/client';
import { useAuth } from '@/auth/AuthContext';
import { Icons } from '@/components/Icons';
import { MonkeyLogo } from '@/components/ui';
import { useTheme } from '@/theme';

const norm = (u: string) => u.trim().replace(/\/+$/, '');

export default function LoginScreen() {
  const t = useTheme();
  const { login, savedEmail, savedPassword, baseUrl, updateBaseUrl } = useAuth();
  const insets = useSafeAreaInsets();

  const [server, setServer] = useState(baseUrl || DEFAULT_BASE_URL);
  const [email, setEmail] = useState(savedEmail);
  const [password, setPassword] = useState(savedPassword);
  const [showPwd, setShowPwd] = useState(false);
  const [busy, setBusy] = useState(false);
  const [phase, setPhase] = useState('');
  const [error, setError] = useState('');
  const [focused, setFocused] = useState<string | null>(null);

  // 视觉常量（与原设计一致，仅精简结构）
  const pageBg = '#F6F7F3';
  const heroGreen = '#1FA855';
  const heroGreen2 = '#1A9C50';
  const sheetBg = '#FFFFFF';
  const fieldBg = '#F4F5F1';
  const fieldBorder = '#E7E8E2';
  const inputText = '#262A27';
  const darkText = '#17181A';
  const iconIdle = '#A9AFA6';
  const loginShadow = { shadowColor: '#143C23', shadowOffset: { width: 0, height: 24 }, shadowOpacity: 0.28, shadowRadius: 25, elevation: 4 };
  const primaryShadow = { shadowColor: heroGreen2, shadowOffset: { width: 0, height: 12 }, shadowOpacity: 0.35, shadowRadius: 13, elevation: 3 };

  const focusProps = (name: string) => ({ onFocus: () => setFocused(name), onBlur: () => setFocused((f) => (f === name ? null : f)) });
  const fieldFrameStyle = (name: string) => ({
    height: 54,
    flexDirection: 'row' as const,
    alignItems: 'center' as const,
    gap: 11,
    paddingHorizontal: 16,
    borderRadius: 15,
    borderWidth: 1.5,
    borderColor: focused === name ? heroGreen : fieldBorder,
    backgroundColor: focused === name ? sheetBg : fieldBg,
  });
  const inputStyle = { flex: 1, minWidth: 0, color: inputText, fontSize: 15.5, fontWeight: '600' as const, paddingVertical: 0 };
  const onSubmit = async () => {
    setError('');
    const target = norm(server);
    if (!target) { setError('请输入服务器域名'); return; }
    if (!/^https?:\/\//i.test(target)) { setError('服务器域名需以 http:// 或 https:// 开头'); return; }
    if (!email.trim() || !password.trim()) { setError('请输入账号和密码'); return; }

    setBusy(true);
    setPhase('正在登录…');
    try {
      // 先切换后端地址，再用它登录（login 内部会用 targetBaseUrl 取验证码）
      if (target !== norm(baseUrl)) await updateBaseUrl(target);
      await login(email, password, target);
      // 导航交给根布局的鉴权守卫：清栈进入主界面
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error)?.message || '登录失败，请重试');
    } finally {
      setBusy(false);
      setPhase('');
    }
  };

  const HeroBackground = (
    <View style={{ position: 'absolute', top: 0, left: 0, right: 0, height: 336, borderBottomLeftRadius: 44, borderBottomRightRadius: 44, overflow: 'hidden' }}>
      <Svg width="100%" height="100%" viewBox="0 0 390 336" preserveAspectRatio="none">
        <Defs>
          <SvgLinearGradient id="heroGrad" x1="0" y1="0" x2="1" y2="1">
            <Stop offset="0" stopColor="#2ED06B" />
            <Stop offset="1" stopColor="#12904A" />
          </SvgLinearGradient>
        </Defs>
        <Rect x={0} y={0} width={390} height={336} fill="url(#heroGrad)" />
        <Circle cx={320} cy={50} r={120} fill="rgba(255,255,255,0.13)" />
        <Circle cx={50} cy={366} r={90} fill="rgba(255,255,255,0.09)" />
        <Circle cx={285} cy={165} r={45} fill="rgba(255,255,255,0.06)" />
      </Svg>
    </View>
  );

  return (
    <KeyboardAvoidingView style={{ flex: 1, backgroundColor: pageBg }} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <StatusBar style="light" />
      {HeroBackground}
      <ScrollView contentContainerStyle={{ flexGrow: 1, paddingHorizontal: 28, paddingBottom: 34, paddingTop: insets.top + 36 }} keyboardShouldPersistTaps="handled">
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 14 }}>
          <View style={[{ width: 60, height: 60, borderRadius: 19, backgroundColor: '#FFFFFF', alignItems: 'center', justifyContent: 'center' }, { shadowColor: '#000000', shadowOffset: { width: 0, height: 12 }, shadowOpacity: 0.22, shadowRadius: 14, elevation: 4 }]}>
            <MonkeyLogo size={42} />
          </View>
          <View>
            <Text style={{ fontSize: 24, fontWeight: '800', color: '#FFFFFF' }}>Ai Lubricant</Text>
            <Text style={{ fontSize: 13, fontWeight: '600', color: 'rgba(255,255,255,0.82)', marginTop: 2, letterSpacing: 1 }}>智能开发平台</Text>
          </View>
        </View>

        <Text style={{ marginTop: 32, fontSize: 30, fontWeight: '800', color: '#FFFFFF' }}>欢迎回来 👋</Text>
        <Text style={{ marginTop: 8, fontSize: 14.5, fontWeight: '500', color: 'rgba(255,255,255,0.85)' }}>填写服务器地址与账号即可登录</Text>

        <View style={[{ marginTop: 30, backgroundColor: sheetBg, borderRadius: 26, paddingTop: 22, paddingHorizontal: 22, paddingBottom: 24, gap: 15 }, loginShadow]}>
          <Text style={{ fontSize: 18, fontWeight: '600', color: darkText }}>登录</Text>

          <View style={fieldFrameStyle('server')}>
            <Icons.link size={19} color={focused === 'server' ? heroGreen : iconIdle} sw={1.9} />
            <TextInput value={server} onChangeText={setServer} placeholder="https://your-domain.com" placeholderTextColor="#B4B9B0"
              autoCapitalize="none" autoCorrect={false} keyboardType="url" editable={!busy}
              style={inputStyle} {...focusProps('server')} />
          </View>

          <View style={fieldFrameStyle('email')}>
            <Icons.mail size={19} color={focused === 'email' ? heroGreen : iconIdle} sw={1.9} />
            <TextInput value={email} onChangeText={setEmail} placeholder="账号 / 邮箱" placeholderTextColor="#B4B9B0"
              autoCapitalize="none" autoCorrect={false} keyboardType="email-address" editable={!busy}
              style={inputStyle} {...focusProps('email')} />
          </View>

          <View style={[fieldFrameStyle('pwd'), { paddingRight: 8 }]}>
            <Icons.lock size={19} color={focused === 'pwd' ? heroGreen : iconIdle} sw={1.9} />
            <TextInput value={password} onChangeText={setPassword} placeholder="请输入密码" placeholderTextColor="#B4B9B0"
              secureTextEntry={!showPwd} autoCapitalize="none" autoCorrect={false} editable={!busy}
              style={inputStyle} onSubmitEditing={onSubmit} {...focusProps('pwd')} />
            <Pressable onPress={() => setShowPwd((v) => !v)} hitSlop={8} style={{ padding: 8 }}>
              {showPwd ? <Icons.eye size={20} color={iconIdle} sw={1.8} /> : <Icons.eyeOff size={20} color={iconIdle} sw={1.8} />}
            </Pressable>
          </View>

          {error ? <Text style={{ color: t.red, fontSize: 13 }}>{error}</Text> : null}

          <Pressable onPress={onSubmit} disabled={busy} style={({ pressed }) => [{ height: 54, backgroundColor: heroGreen2, borderRadius: 15, alignItems: 'center', justifyContent: 'center', marginTop: 4 }, primaryShadow, (busy || pressed) && { opacity: busy ? 0.55 : 0.86 }]}>
            {busy ? (
              <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
                <ActivityIndicator color="#FFFFFF" size="small" />
                <Text style={{ color: '#FFFFFF', fontSize: 16, fontWeight: '800' }}>{phase || '登录中…'}</Text>
              </View>
            ) : <Text style={{ color: '#FFFFFF', fontSize: 16, fontWeight: '800', letterSpacing: 2 }}>登 录</Text>}
          </Pressable>
        </View>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}
