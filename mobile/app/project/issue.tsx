import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import React, { useCallback, useEffect, useState } from 'react';
import { Alert, Modal, Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { ApiError, assignIssue, confirmIssue, listIssues, listModels, listNodes } from '@/api/client';
import { listParentKeys, type ParentKeyItem, type TaskProvider } from '@/api/task';
import type { Model, Node, ProjectIssue } from '@/api/types';
import { LabeledInput, SearchableSelect, Segmented } from '@/components/admin-ui';
import { Card, EmptyView, GlassNav, LoadingView, PrimaryButton, Scrim, StatusBadge } from '@/components/ui';
import { ModelSheet } from '@/components/sheets';
import { Icons, Spinner } from '@/components/Icons';
import { modelLabel } from '@/config';
import { issueNeedsConfirmation, issueStatusLabel, issueTypeLabel } from '@/utils/issues';
import { spacing, useTheme, type Theme } from '@/theme';

export default function IssueDetailScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { projectId, issueId } = useLocalSearchParams<{ projectId: string; issueId: string }>();
  const [issue, setIssue] = useState<ProjectIssue | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');
  const [working, setWorking] = useState(false);

  // 启动任务弹窗：显式选择 provider、执行节点、模型和父 Key。
  const [assignOpen, setAssignOpen] = useState(false);
  const [nodes, setNodes] = useState<Node[]>([]);
  const [models, setModels] = useState<Model[]>([]);
  const [parentKeys, setParentKeys] = useState<ParentKeyItem[]>([]);
  const [provider, setProvider] = useState<TaskProvider>('opencode');
  const [nodeId, setNodeId] = useState('');
  const [modelId, setModelId] = useState('');
  const [parentKeyId, setParentKeyId] = useState('');
  const [expectedClientId, setExpectedClientId] = useState('');
  const [maxRequests, setMaxRequests] = useState('');
  const [maxTokens, setMaxTokens] = useState('');
  const [picking, setPicking] = useState<null | 'model' | 'node' | 'key'>(null);
  const [assigning, setAssigning] = useState(false);

  const load = useCallback(async () => {
    if (!projectId) return;
    try {
      const rows = await listIssues(projectId);
      setIssue(rows.find((row) => row.id === issueId) || null);
      setError('');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '加载失败，请重试');
    }
  }, [issueId, projectId]);

  useFocusEffect(useCallback(() => {
    let active = true;
    void load().finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [load]));

  const refresh = useCallback(async () => {
    setRefreshing(true);
    await load();
    setRefreshing(false);
  }, [load]);

  // 打开启动弹窗时预取节点、模型和父 Key，默认挑在线非 passive 的空闲节点。
  useEffect(() => {
    if (!assignOpen) return;
    (async () => {
      try {
        const [nds, mds, keys] = await Promise.all([listNodes(), listModels(), listParentKeys()]);
        const usableNodes = nds.filter((node) => node.connected && !node.is_passive && node.node_role !== 'management' && node.node_role !== 'passive_management' && (node.active_sessions ?? 0) === 0);
        const usableKeys = keys.filter((key) => !key.disabled);
        setNodes(usableNodes);
        setModels(mds);
        setParentKeys(usableKeys);
        if (!nodeId) setNodeId(usableNodes[0]?.node_id || '');
        if (!modelId && mds[0]?.id) setModelId(mds[0].id!);
        if (!parentKeyId && usableKeys[0]) setParentKeyId(String(usableKeys[0].id));
      } catch {
        /* 容错：预取失败不阻塞弹窗，用户可看到空列表 */
      }
    })();
  }, [assignOpen, nodeId, modelId, parentKeyId]);

  const confirm = useCallback(async (approve: boolean) => {
    if (!projectId || !issueId || working) return;
    setWorking(true);
    try {
      const result = await confirmIssue(projectId, issueId, approve);
      if (result?.issue) setIssue(result.issue);
      else await load();
      Alert.alert(approve ? '已确认' : '已退回', approve ? '内容已确认，后续任务可以继续。' : '已退回给 agent 修改。');
    } catch (e) {
      Alert.alert('操作失败', e instanceof ApiError ? e.message : '请稍后重试');
    } finally {
      setWorking(false);
    }
  }, [issueId, load, projectId, working]);

  const doAssign = useCallback(async () => {
    if (!projectId || !issueId) return;
    if (!nodeId || !modelId || !parentKeyId) { Alert.alert('请选择执行节点、模型和父 API Key'); return; }
    if (provider === 'codex') {
      Alert.alert('暂不支持', 'Issue 自动生成的首条内容当前无法在提交前稳定取得，暂不能使用 Codex 启动。');
      return;
    }
    setAssigning(true);
    try {
      const result = await assignIssue(projectId, issueId, {
        cli_name: provider,
        model_id: modelId,
        node_id: nodeId,
        parent_api_key_id: Number(parentKeyId),
        ...((maxRequests || maxTokens) ? {
          usage_limit: {
            ...(maxRequests ? { max_requests: Number(maxRequests) } : {}),
            ...(maxTokens ? { max_total_tokens: Number(maxTokens) } : {}),
          },
        } : {}),
      });
      setAssignOpen(false);
      const taskId = result?.task?.id;
      Alert.alert('任务已启动', '可立即进入任务工作区查看进度。', [
        { text: '留在当前' },
        taskId
          ? { text: '查看任务', onPress: () => router.push(`/task/${taskId}`) }
          : { text: '去任务列表', onPress: () => router.push('/(tabs)/tasks') },
      ]);
      if (result?.issue) setIssue(result.issue); else await load();
    } catch (e) {
      Alert.alert('启动失败', e instanceof ApiError ? e.message : '请稍后重试');
    } finally {
      setAssigning(false);
    }
  }, [projectId, issueId, nodeId, modelId, parentKeyId, provider, maxRequests, maxTokens, load, router]);

  if (loading) return <LoadingView label="加载 Issue…" />;
  if (!issue) return <View style={{ flex: 1, backgroundColor: t.bg }}><GlassNav title="Issue" onBack={() => router.back()} /><EmptyView icon="alert" title="Issue 不存在" subtitle={error || '可能已被删除'} /></View>;

  const isBug = issue.type === 'bug';
  const canAssign = issue.status === 'unassigned';
  const selectedModel = models.find((m) => m.id === modelId);
  const selectedNode = nodes.find((n) => n.node_id === nodeId);
  const selectedKey = parentKeys.find((key) => String(key.id) === parentKeyId);

  return (
    <View style={{ flex: 1, backgroundColor: t.bg }}>
      <ScrollView
        contentContainerStyle={{ paddingTop: insets.top + 70, paddingHorizontal: spacing.pad, paddingBottom: insets.bottom + 96, gap: 14 }}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={refresh} tintColor={t.tx3} />}
      >
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: 8 }}>
          <Text style={{ flex: 1, fontSize: 22, fontWeight: '800', color: t.tx }}>{issue.title || '未命名'}</Text>
          <StatusBadge status={issue.status} />
        </View>
        <Text style={{ color: t.tx3, fontSize: 12 }}>{issueTypeLabel(issue.type)} · 优先级 P{issue.priority ?? 2} · {issueStatusLabel(issue.status)}</Text>

        <Card style={{ padding: 15, gap: 7 }}>
          <Text style={{ color: t.tx3, fontSize: 12, fontWeight: '700' }}>{isBug ? '问题描述 / 复现方式' : '需求描述'}</Text>
          <Text style={{ color: t.tx, fontSize: 15, lineHeight: 23 }}>{issue.requirement_document || '暂无内容'}</Text>
        </Card>

        {issue.design_document ? <Card style={{ padding: 15, gap: 7 }}><Text style={{ color: t.tx3, fontSize: 12, fontWeight: '700' }}>设计文档</Text><Text style={{ color: t.tx, fontSize: 15, lineHeight: 23 }}>{issue.design_document}</Text></Card> : null}
        {issue.bug_reason ? <Card style={{ padding: 15, gap: 7 }}><Text style={{ color: t.tx3, fontSize: 12, fontWeight: '700' }}>Bug 根因</Text><Text style={{ color: t.tx, fontSize: 15, lineHeight: 23 }}>{issue.bug_reason}</Text></Card> : null}
        {issue.resolution_note ? <Card style={{ padding: 15, gap: 7 }}><Text style={{ color: t.tx3, fontSize: 12, fontWeight: '700' }}>完成说明</Text><Text style={{ color: t.tx, fontSize: 15, lineHeight: 23 }}>{issue.resolution_note}</Text></Card> : null}
        {issue.pending_items?.length ? <Card style={{ padding: 15, gap: 8 }}><Text style={{ color: t.tx3, fontSize: 12, fontWeight: '700' }}>待确认项</Text>{issue.pending_items.map((item, index) => <Text key={item.id || index} style={{ color: t.tx, fontSize: 14 }}>• {item.content || '未命名待确认项'} {item.status === 'resolved' ? '（已解决）' : '（待确认）'}</Text>)}</Card> : null}

        {issueNeedsConfirmation(issue) ? <View style={{ flexDirection: 'row', gap: 10 }}><PrimaryButton block label={working ? '处理中…' : '确认通过'} disabled={working} onPress={() => void confirm(true)} style={{ flex: 1 }} /><PrimaryButton block label="退回修改" disabled={working} onPress={() => void confirm(false)} style={{ flex: 1, backgroundColor: t.bg3 }} /></View> : null}
      </ScrollView>

      {canAssign ? (
        <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, paddingHorizontal: spacing.pad, paddingTop: 12, paddingBottom: insets.bottom + 12, backgroundColor: t.bg, borderTopWidth: StyleSheet.hairlineWidth, borderColor: t.line }}>
          <PrimaryButton block label="启动任务" icon="cube" onPress={() => setAssignOpen(true)} />
        </View>
      ) : null}
      <GlassNav title={isBug ? 'Bug 详情' : '需求详情'} onBack={() => router.back()} />

      {/* 启动任务弹窗：显式选择 provider、执行节点、模型和父 Key。 */}
      <Modal visible={assignOpen} transparent animationType="slide" onRequestClose={() => setAssignOpen(false)} statusBarTranslucent>
        <Scrim onPress={() => setAssignOpen(false)} />
        <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, backgroundColor: t.bg2, borderTopLeftRadius: 24, borderTopRightRadius: 24, borderTopWidth: StyleSheet.hairlineWidth, borderColor: t.line2, paddingBottom: insets.bottom + 16, ...t.shLift }}>
          <View style={{ width: 38, height: 4, borderRadius: 99, backgroundColor: t.line2, alignSelf: 'center', marginTop: 10, marginBottom: 4 }} />
          <Text style={{ paddingHorizontal: 18, paddingTop: 8, paddingBottom: 12, fontSize: 16, fontWeight: '700', color: t.tx }}>启动任务</Text>
          <ScrollView style={{ maxHeight: 500 }} contentContainerStyle={{ paddingHorizontal: 12, gap: 8 }} keyboardShouldPersistTaps="handled">
            <Segmented label="执行工具" value={provider} options={[{ value: 'opencode', label: 'OpenCode' }, { value: 'claude', label: 'Claude Code' }]} onChange={setProvider} hint="Codex Issue 任务需预先确定首条内容，当前入口暂不提供。" />
            <AssignRow icon="server" label="执行节点" value={selectedNode ? (selectedNode.node_name || selectedNode.node_id || '已选择') : (nodes.length ? '选择节点' : '无可用节点')} t={t} onPress={() => setPicking('node')} />
            <AssignRow icon="cube" label="模型" value={selectedModel ? modelLabel(selectedModel) : '选择模型'} t={t} onPress={() => setPicking('model')} divider />
            <AssignRow icon="lock" label="父 API Key" value={selectedKey?.name || selectedKey?.key_masked || '选择可用父 Key'} t={t} onPress={() => setPicking('key')} divider />
            {provider === 'codex' ? <LabeledInput label="Codex installation_id" value={expectedClientId} onChangeText={setExpectedClientId} /> : null}
            <View style={{ flexDirection: 'row', gap: 8 }}><View style={{ flex: 1 }}><LabeledInput label="最大请求数" value={maxRequests} onChangeText={setMaxRequests} keyboardType="numeric" placeholder="不限制" /></View><View style={{ flex: 1 }}><LabeledInput label="最大 Token" value={maxTokens} onChangeText={setMaxTokens} keyboardType="numeric" placeholder="不限制" /></View></View>
            <View style={{ height: 4 }} />
            <Pressable onPress={doAssign} disabled={assigning || !nodeId || !modelId || !parentKeyId || provider === 'codex'} style={({ pressed }) => [{ height: 52, borderRadius: 16, backgroundColor: t.ac, alignItems: 'center', justifyContent: 'center', flexDirection: 'row', gap: 8 }, (assigning || !nodeId || !modelId || !parentKeyId || provider === 'codex') && { opacity: 0.45 }, pressed && { transform: [{ scale: 0.98 }] }]}>
              {assigning ? <Spinner size={18} color={t.acInk} sw={2.4} /> : <Icons.arrowRight size={18} color={t.acInk} sw={2.4} />}
              <Text style={{ color: t.acInk, fontSize: 16, fontWeight: '800' }}>{assigning ? '启动中…' : '启动任务'}</Text>
            </Pressable>
          </ScrollView>
        </View>
      </Modal>

      {/* 模型选择 */}
      <ModelSheet visible={picking === 'model'} models={models} selectedId={modelId} onPick={(id) => { setModelId(id); setPicking(null); }} onClose={() => setPicking(null)} />

      <SearchableSelect
        visible={picking === 'key'}
        title="选择父 API Key"
        options={parentKeys.map((key) => ({ value: String(key.id), label: key.name || key.key_masked, sub: `${key.source} · ${key.key_masked}` }))}
        selected={parentKeyId ? [parentKeyId] : []}
        onChange={(values) => { setParentKeyId(values[0] || ''); setPicking(null); }}
        onClose={() => setPicking(null)}
      />

      {/* 节点选择：简单底部列表 */}
      <Modal visible={picking === 'node'} transparent animationType="slide" onRequestClose={() => setPicking(null)} statusBarTranslucent>
        <Scrim onPress={() => setPicking(null)} />
        <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, maxHeight: '70%', backgroundColor: t.bg2, borderTopLeftRadius: 24, borderTopRightRadius: 24, borderTopWidth: StyleSheet.hairlineWidth, borderColor: t.line2, paddingBottom: insets.bottom + 16, ...t.shLift }}>
          <View style={{ width: 38, height: 4, borderRadius: 99, backgroundColor: t.line2, alignSelf: 'center', marginTop: 10, marginBottom: 4 }} />
          <Text style={{ paddingHorizontal: 18, paddingTop: 8, paddingBottom: 10, fontSize: 16, fontWeight: '700', color: t.tx }}>选择执行节点</Text>
          <ScrollView style={{ paddingHorizontal: 12 }}>
            {nodes.map((n) => {
              const on = n.node_id === nodeId;
              const I = n.connected ? Icons.server : Icons.dot;
              return (
                <Pressable key={n.node_id || ''} onPress={() => { setNodeId(n.node_id || ''); setPicking(null); }} style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 12, paddingVertical: 13, borderRadius: 13, backgroundColor: on ? t.acGhost : 'transparent' }, pressed && !on && { backgroundColor: t.bg3 }]}>
                  <View style={{ width: 36, height: 36, borderRadius: 10, backgroundColor: t.bg4, alignItems: 'center', justifyContent: 'center' }}><I size={18} color={n.connected ? t.acTx : t.tx3} sw={1.9} /></View>
                  <View style={{ flex: 1, minWidth: 0 }}>
                    <Text numberOfLines={1} style={{ fontSize: 14.5, fontWeight: '600', color: t.tx }}>{n.node_name || n.node_id || '未命名节点'}</Text>
                    <Text style={{ fontSize: 11.5, color: n.connected ? t.acTx : t.tx3, marginTop: 2 }}>{n.connected ? (n.is_passive ? '被动分组节点' : '在线') : '离线'}</Text>
                  </View>
                  {on ? <Icons.check size={18} color={t.acTx} sw={2.4} /> : null}
                </Pressable>
              );
            })}
            {nodes.length === 0 ? <Text style={{ textAlign: 'center', color: t.tx3, paddingVertical: 24 }}>没有可用节点</Text> : null}
          </ScrollView>
        </View>
      </Modal>
    </View>
  );
}

function AssignRow({ icon, label, value, t, onPress, divider }: { icon: string; label: string; value: string; t: Theme; onPress: () => void; divider?: boolean }) {
  const I = Icons[icon] ?? Icons.dot;
  return (
    <Pressable onPress={onPress} style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 12, paddingVertical: 14, borderRadius: 13, borderTopWidth: divider ? StyleSheet.hairlineWidth : 0, borderColor: t.line }, pressed && { backgroundColor: t.bg3 }]}>
      <I size={18} color={t.tx2} sw={1.8} />
      <Text style={{ fontSize: 14.5, fontWeight: '600', color: t.tx }}>{label}</Text>
      <Text numberOfLines={1} style={{ marginLeft: 'auto', color: t.tx3, fontSize: 13 }}>{value}</Text>
      <Icons.chevron size={16} color={t.tx3} sw={1.9} />
    </Pressable>
  );
}
