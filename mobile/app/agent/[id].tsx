/**
 * Agent 对话详情：历史回放 + SSE 流式收发。
 *
 * 不复用任务 WebSocket 的 stream/control（后端那套接口不存在）；走 /agent/conversations
 * 系列 REST + /agent/conversations/{id}/messages 的 text/event-stream。
 */
import { useLocalSearchParams, useRouter } from 'expo-router';
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { ActivityIndicator, FlatList, Pressable, Text, TextInput, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { useAgentConversation } from '@/hooks/useAgentConversation';
import type { ChatMessage } from '@/messages/handler';
import { StreamBlock } from '@/components/StreamBlocks';
import { GlassNav, LoadingView, EmptyView, Toast } from '@/components/ui';
import { Icons } from '@/components/Icons';
import { spacing, useTheme } from '@/theme';

export default function AgentConversationScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { id } = useLocalSearchParams<{ id: string }>();
  const conv = useAgentConversation(id);
  const [draft, setDraft] = useState('');
  const [toast, setToast] = useState<string | null>(null);
  const listRef = useRef<FlatList<ChatMessage>>(null);

  useEffect(() => {
    if (!toast) return;
    const tm = setTimeout(() => setToast(null), 1800);
    return () => clearTimeout(tm);
  }, [toast]);

  // 有新消息时滚到底（流式增量会高频触发）。
  const len = conv.messages.length;
  const last = conv.messages[len - 1];
  const lastText = last?.kind === 'agent' ? last.text : undefined;
  useEffect(() => {
    if (!len) return;
    listRef.current?.scrollToEnd({ animated: true });
  }, [len, lastText]);

  const onSubmit = () => {
    const text = draft.trim();
    if (!text || conv.streaming) return;
    setDraft('');
    conv.send(text);
  };

  const renderItem = ({ item, index }: { item: ChatMessage; index: number }) => {
    const isLast = index === conv.messages.length - 1;
    const streaming = isLast && conv.streaming && (item.kind === 'agent' || item.kind === 'tool');
    return <StreamBlock message={item} isStreaming={streaming} onCopy={(txt) => { void txt; }} />;
  };

  const keyExtractor = (m: ChatMessage) => m.id;
  const content = useMemo(() => conv.messages, [conv.messages]);

  if (conv.loading && !conv.messages.length) {
    return <View style={{ flex: 1, backgroundColor: t.bg }}><LoadingView label="加载对话…" /><GlassNav title={conv.conversation?.title || 'Agent 对话'} onBack={() => router.back()} /></View>;
  }
  if (conv.error && !conv.messages.length) {
    return <View style={{ flex: 1, backgroundColor: t.bg }}><EmptyView title="加载失败" subtitle={conv.error} icon="alert" /><GlassNav title="Agent 对话" onBack={() => router.back()} /></View>;
  }

  return (
    <View style={{ flex: 1, backgroundColor: t.bg }}>
      <FlatList
        ref={listRef}
        data={content}
        keyExtractor={keyExtractor}
        renderItem={renderItem}
        contentContainerStyle={{ paddingTop: insets.top + 64, paddingHorizontal: spacing.pad, paddingBottom: insets.bottom + 96, gap: 14, flexGrow: 1 }}
        onContentSizeChange={() => listRef.current?.scrollToEnd({ animated: false })}
        ListEmptyComponent={<EmptyView title="开始与 Agent 对话" subtitle="在下方输入你的问题" icon="sparkle" />}
        keyboardShouldPersistTaps="handled"
      />
      <GlassNav title={conv.conversation?.title || 'Agent 对话'} onBack={() => router.back()} right={(
        <View style={{ flexDirection: 'row', alignItems: 'center' }}>
          <Pressable onPress={() => router.push('/agent/manage' as never)} hitSlop={8} style={{ padding: 8 }}><Icons.settings size={19} color={t.tx2} sw={2} /></Pressable>
          {conv.streaming ? <Pressable onPress={conv.abort} hitSlop={8} style={{ padding: 8, flexDirection: 'row', alignItems: 'center', gap: 5 }}><Icons.stop size={16} color={t.red} sw={2.2} /><Text style={{ color: t.red, fontSize: 13.5, fontWeight: '700' }}>停止</Text></Pressable> : null}
        </View>
      )} />

      <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, paddingHorizontal: spacing.pad, paddingTop: 8, paddingBottom: insets.bottom + 8, backgroundColor: t.bg, borderTopWidth: 1, borderColor: t.line, flexDirection: 'row', gap: 8, alignItems: 'flex-end' }}>
        <TextInput
          value={draft}
          onChangeText={setDraft}
          placeholder={conv.streaming ? 'Agent 正在回复…' : '给 Agent 发消息'}
          placeholderTextColor={t.tx3}
          editable={!conv.streaming}
          multiline
          style={{ flex: 1, minHeight: 40, maxHeight: 120, color: t.tx, fontSize: 15, paddingHorizontal: 14, paddingVertical: 9, borderRadius: 16, backgroundColor: t.bg2, borderWidth: 1, borderColor: t.line2 }}
          onSubmitEditing={onSubmit}
        />
        <Pressable onPress={onSubmit} disabled={conv.streaming || !draft.trim()} style={({ pressed }) => [{ width: 44, height: 44, borderRadius: 99, backgroundColor: t.ac, alignItems: 'center', justifyContent: 'center' }, (conv.streaming || !draft.trim()) && { opacity: 0.4 }, pressed && { transform: [{ scale: 0.9 }] }]}>
          {conv.streaming ? <ActivityIndicator color={t.acInk} size="small" /> : <Icons.send size={19} color={t.acInk} sw={2.2} />}
        </Pressable>
      </View>

      {toast ? <Toast text={toast} bottom={insets.bottom + 72} /> : null}
    </View>
  );
}
