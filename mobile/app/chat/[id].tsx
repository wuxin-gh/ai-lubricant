/**
 * 聊天会话详情：OpenAI 兼容 SSE 流式收发。
 *
 * 与 Agent 详情（useAgentConversation，agent loop + 工具卡）不同：聊天是纯文本对话，
 * 历史只存 user/assistant 文本，发送走 /agent/chat/send 的 OpenAI SSE。
 */
import { useLocalSearchParams, useRouter } from 'expo-router';
import React, { useEffect, useRef, useState } from 'react';
import { ActivityIndicator, Alert, FlatList, Pressable, Text, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { useChatConversation } from '@/hooks/useChatConversation';
import { listChatModels, listUsableKeys, type AvailableModel, type RuntimeKeyItem } from '@/api/agent';
import type { ChatMessage } from '@/messages/handler';
import { StreamBlock } from '@/components/StreamBlocks';
import { AdminSheet, LabeledInput, SearchableSelect, SwitchRow } from '@/components/admin-ui';
import { EmptyView, GlassNav, LoadingView, Toast } from '@/components/ui';
import { Icons } from '@/components/Icons';
import { spacing, useTheme } from '@/theme';

export default function ChatConversationScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { id } = useLocalSearchParams<{ id: string }>();

  const [keys, setKeys] = useState<RuntimeKeyItem[]>([]);
  const [models, setModels] = useState<AvailableModel[]>([]);
  const [apiKeyId, setApiKeyId] = useState<number | null>(null);
  const [model, setModel] = useState('');

  // 会话里 chat_settings 可能有上次选的 key/model；先用预取兜底，加载后回填。
  const conv = useChatConversation(id, { apiKeyId, model });
  const [draft, setDraft] = useState('');
  const [contextOpen, setContextOpen] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  const [keyOpen, setKeyOpen] = useState(false);
  const [systemPrompt, setSystemPrompt] = useState('');
  const [temperature, setTemperature] = useState('0.7');
  const [maxTokens, setMaxTokens] = useState('4096');
  const [streamEnabled, setStreamEnabled] = useState(true);
  const [contextSaving, setContextSaving] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const listRef = useRef<FlatList<ChatMessage>>(null);

  useEffect(() => {
    const c = conv.conversation;
    if (!c) return;
    const s = (c.chat_settings ?? {}) as { temperature?: number; maxTokens?: number; max_tokens?: number; stream?: boolean };
    setSystemPrompt(c.system_prompt || '');
    setTemperature(String(s.temperature ?? 0.7));
    setMaxTokens(String(s.maxTokens ?? s.max_tokens ?? 4096));
    setStreamEnabled(s.stream !== false);
  }, [conv.conversation]);

  const selectKey = async (nextKeyId: number) => {
    setApiKeyId(nextKeyId);
    const nextModels = await listChatModels(nextKeyId).catch(() => [] as AvailableModel[]);
    setModels(nextModels);
    if (!nextModels.some((item) => item.id === model)) setModel(nextModels[0]?.id || '');
  };

  const saveContext = async () => {
    const temp = Number(temperature); const max = Number(maxTokens);
    if (!Number.isFinite(temp) || temp < 0 || temp > 2) { Alert.alert('温度需在 0 到 2 之间'); return; }
    if (!Number.isFinite(max) || max <= 0) { Alert.alert('最大输出 Token 必须为正数'); return; }
    setContextSaving(true);
    try {
      const old = conv.conversation?.chat_settings ?? {};
      await conv.updateContext({ system_prompt: systemPrompt, model, chat_settings: { ...old, apiKeyId, model, temperature: temp, maxTokens: Math.floor(max), stream: streamEnabled } });
      setContextOpen(false); setToast('对话上下文已保存');
    } catch (e) { Alert.alert('保存失败', (e as Error)?.message || '请稍后重试'); }
    finally { setContextSaving(false); }
  };

  useEffect(() => {
    (async () => {
      const k = await listUsableKeys().catch(() => [] as RuntimeKeyItem[]);
      setKeys(k);
      if (!k.length) return;
      const cs = conv.conversation?.chat_settings as { apiKeyId?: number; model?: string } | null | undefined;
      const wantedKey = cs?.apiKeyId && k.some((item) => item.id === cs.apiKeyId) ? cs.apiKeyId : k[0].id;
      const wantedModel = conv.conversation?.model || cs?.model || '';
      setApiKeyId(wantedKey);
      const m = await listChatModels(wantedKey).catch(() => [] as AvailableModel[]);
      setModels(m);
      setModel(m.some((item) => item.id === wantedModel) ? wantedModel : m[0]?.id || '');
    })();
  }, [conv.conversation?.id]);

  useEffect(() => {
    if (!toast) return;
    const tm = setTimeout(() => setToast(null), 1800);
    return () => clearTimeout(tm);
  }, [toast]);

  const len = conv.messages.length;
  const last = conv.messages[len - 1];
  const lastText = last?.kind === 'agent' ? last.text : undefined;
  useEffect(() => {
    if (!len) return;
    listRef.current?.scrollToEnd({ animated: true });
  }, [len, lastText]);

  const onSubmit = () => {
    const text = draft.trim();
    if (!text || conv.streaming || !apiKeyId || !model) return;
    setDraft('');
    conv.send(text);
  };

  const renderItem = ({ item, index }: { item: ChatMessage; index: number }) => {
    const isLast = index === conv.messages.length - 1;
    const streaming = isLast && conv.streaming && (item.kind === 'agent');
    return <StreamBlock message={item} isStreaming={streaming} onCopy={(txt) => { void txt; }} />;
  };

  if (conv.loading && !conv.messages.length) {
    return <View style={{ flex: 1, backgroundColor: t.bg }}><LoadingView label="加载对话…" /><GlassNav title={conv.conversation?.title || '聊天'} onBack={() => router.back()} /></View>;
  }
  if (conv.error && !conv.messages.length) {
    return <View style={{ flex: 1, backgroundColor: t.bg }}><EmptyView title="加载失败" subtitle={conv.error} icon="alert" /><GlassNav title="聊天" onBack={() => router.back()} /></View>;
  }

  const ready = !!apiKeyId && !!model;

  return (
    <View style={{ flex: 1, backgroundColor: t.bg }}>
      <FlatList
        ref={listRef}
        data={conv.messages}
        keyExtractor={(m) => m.id}
        renderItem={renderItem}
        contentContainerStyle={{ paddingTop: insets.top + 64, paddingHorizontal: spacing.pad, paddingBottom: insets.bottom + 96, gap: 14, flexGrow: 1 }}
        onContentSizeChange={() => listRef.current?.scrollToEnd({ animated: false })}
        ListEmptyComponent={<EmptyView title="开始聊天" subtitle={ready ? '在下方输入你的问题' : '请先在右上角选择 Key 与模型'} icon="mail" />}
        keyboardShouldPersistTaps="handled"
      />
      <GlassNav
        title={conv.conversation?.title || '聊天'}
        onBack={() => router.back()}
        right={
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 3 }}>
            <Pressable onPress={() => setContextOpen(true)} hitSlop={8} style={{ padding: 8 }}><Icons.settings size={19} color={t.tx2} sw={2} /></Pressable>
            {conv.streaming ? (
              <Pressable onPress={conv.abort} hitSlop={6} style={{ padding: 8, flexDirection: 'row', alignItems: 'center', gap: 4 }}>
                <Icons.stop size={15} color={t.red} sw={2.2} />
                <Text style={{ color: t.red, fontSize: 13, fontWeight: '700' }}>停止</Text>
              </Pressable>
            ) : null}
          </View>
        }
      />
      <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, paddingHorizontal: spacing.pad, paddingTop: 8, paddingBottom: insets.bottom + 8, backgroundColor: t.bg, borderTopWidth: 1, borderColor: t.line, flexDirection: 'row', gap: 8, alignItems: 'flex-end' }}>
        <TextInput
          value={draft}
          onChangeText={setDraft}
          placeholder={conv.streaming ? '正在回复…' : ready ? '给模型发消息' : '请先选择 Key 与模型'}
          placeholderTextColor={t.tx3}
          editable={ready && !conv.streaming}
          multiline
          style={{ flex: 1, minHeight: 40, maxHeight: 120, color: t.tx, fontSize: 15, paddingHorizontal: 14, paddingVertical: 9, borderRadius: 16, backgroundColor: t.bg2, borderWidth: 1, borderColor: t.line2 }}
          onSubmitEditing={onSubmit}
        />
        <Pressable onPress={onSubmit} disabled={conv.streaming || !draft.trim() || !ready} style={({ pressed }) => [{ width: 44, height: 44, borderRadius: 99, backgroundColor: t.ac, alignItems: 'center', justifyContent: 'center' }, (conv.streaming || !draft.trim() || !ready) && { opacity: 0.4 }, pressed && { transform: [{ scale: 0.9 }] }]}>
          {conv.streaming ? <ActivityIndicator color={t.acInk} size="small" /> : <Icons.send size={19} color={t.acInk} sw={2.2} />}
        </Pressable>
      </View>
      {toast ? <Toast text={toast} bottom={insets.bottom + 72} /> : null}
      <AdminSheet visible={contextOpen} title="对话设置" onClose={() => setContextOpen(false)} submitLabel={contextSaving ? '保存中…' : '保存设置'} onSubmit={saveContext} submitting={contextSaving}>
        <Text style={{ color: t.tx3, fontSize: 11.5, lineHeight: 17 }}>模型、API Key 与上下文会保存到当前会话；历史消息会继续作为后续上下文发送。</Text>
        <Pressable onPress={() => setKeyOpen(true)} style={{ minHeight: 48, borderRadius: 13, backgroundColor: t.bg3, paddingHorizontal: 13, paddingVertical: 10, flexDirection: 'row', alignItems: 'center', gap: 9 }}><Icons.key size={16} color={t.tx2} sw={2} /><View style={{ flex: 1 }}><Text style={{ color: t.tx3, fontSize: 11 }}>API KEY</Text><Text numberOfLines={1} style={{ color: t.tx, fontWeight: '700', marginTop: 2 }}>{keys.find((k) => k.id === apiKeyId)?.name || keys.find((k) => k.id === apiKeyId)?.key_masked || '请选择'}</Text></View><Icons.chevron size={16} color={t.tx3} /></Pressable>
        <Pressable onPress={() => setModelOpen(true)} style={{ minHeight: 48, borderRadius: 13, backgroundColor: t.bg3, paddingHorizontal: 13, paddingVertical: 10, flexDirection: 'row', alignItems: 'center', gap: 9 }}><Icons.search size={16} color={t.tx2} sw={2} /><View style={{ flex: 1 }}><Text style={{ color: t.tx3, fontSize: 11 }}>模型</Text><Text numberOfLines={1} style={{ color: t.tx, fontWeight: '700', marginTop: 2 }}>{models.find((m) => m.id === model)?.name || models.find((m) => m.id === model)?.remark || model || '搜索并选择模型'}</Text>{model ? <Text numberOfLines={1} style={{ color: t.tx3, fontFamily: 'monospace', fontSize: 10.5, marginTop: 2 }}>{model}</Text> : null}</View><Icons.chevron size={16} color={t.tx3} /></Pressable>
        <LabeledInput label="系统提示词" value={systemPrompt} onChangeText={setSystemPrompt} multiline placeholder="例如：你是一位严谨的编程助手…" />
        <LabeledInput label="温度" value={temperature} onChangeText={setTemperature} keyboardType="numeric" hint="0–2" />
        <LabeledInput label="最大输出 Token" value={maxTokens} onChangeText={setMaxTokens} keyboardType="numeric" />
        <SwitchRow label="流式输出" value={streamEnabled} onValueChange={setStreamEnabled} />
        <Text style={{ color: t.tx3, fontSize: 11 }}>历史上下文：{conv.messages.filter((m) => m.kind === 'user' || m.kind === 'agent').length} 条消息</Text>
      </AdminSheet>
      <SearchableSelect visible={keyOpen} title="选择 API Key" options={keys.map((k) => ({ value: String(k.id), label: k.name || k.key_masked, sub: k.key_masked }))} selected={apiKeyId ? [String(apiKeyId)] : []} onChange={(values) => { const next = Number(values[0]); if (next) void selectKey(next); }} onClose={() => setKeyOpen(false)} />
      <SearchableSelect visible={modelOpen} title="选择模型" options={models.map((m) => ({ value: m.id, label: m.name || m.remark || m.id, sub: m.id, keywords: m.description }))} selected={model ? [model] : []} onChange={(values) => setModel(values[0] || '')} onClose={() => setModelOpen(false)} emptyText="该 API Key 没有可用模型" />
    </View>
  );
}
