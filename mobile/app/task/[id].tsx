/**
 * Canonical Task 工作区：概要 + 实时对话 + 文件 + 活动/日志 + 终端。
 *
 * 只调用 Task REST/SSE/workspace 接口，不再依赖旧 Editor 会话或 VM/control WebSocket。
 * files/terminal/message 在 runtime offline 时返回 409，页面提示重启任务后重试。
 */
import { useLocalSearchParams, useRouter } from 'expo-router';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, AppState, Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { ApiError } from '@/api/client';
import {
  cancelUserTask,
  deleteUserTask,
  disableUserTaskKey,
  fetchGatewayModels,
  getUserTask,
  getUserTaskStats,
  listUserTaskLogs,
  restartUserTask,
  rotateUserTaskKey,
  stopUserTask,
  switchUserTaskModel,
  type GatewayModelOption,
  type UserTaskDetail,
  type UserTaskStats,
} from '@/api/task';
import { useBackgroundPolling } from '@/hooks/useBackgroundPolling';
import { GlassNav, LoadingView, EmptyView, Toast } from '@/components/ui';
import { SearchableSelect } from '@/components/admin-ui';
import { Icons } from '@/components/Icons';
import { TaskConversationPanel } from '@/features/task/TaskConversationPanel';
import { TaskFilesPanel } from '@/features/task/TaskFilesPanel';
import { TaskLogsPanel } from '@/features/task/TaskLogsPanel';
import { TaskResourcePanel } from '@/features/task/TaskResourcePanel';
import { TaskTerminalPanel } from '@/features/task/TaskTerminalPanel';
import { taskDisplayName } from '@/utils/format';
import { spacing, useTheme } from '@/theme';

const POLL_INTERVAL = 5000;

type Tab = 'conversation' | 'files' | 'logs' | 'terminal' | 'settings';

const TABS: { key: Tab; label: string; icon: string }[] = [
  { key: 'conversation', label: '对话', icon: 'mail' },
  { key: 'files', label: '文件', icon: 'folder' },
  { key: 'logs', label: '日志', icon: 'file' },
  { key: 'terminal', label: '终端', icon: 'terminal' },
  { key: 'settings', label: '设置', icon: 'sparkle' },
];

function formatTokens(n?: number): string {
  if (!n) return '0';
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return String(n);
}

export default function TaskWorkspaceScreen() {
  const t = useTheme();
  const insets = useSafeAreaInsets();
  const router = useRouter();
  const { id } = useLocalSearchParams<{ id: string }>();

  const [task, setTask] = useState<UserTaskDetail | null>(null);
  const [stats, setStats] = useState<UserTaskStats>({ input_tokens: 0, output_tokens: 0, total_tokens: 0 });
  const [models, setModels] = useState<GatewayModelOption[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState<null | 'stop' | 'delete' | 'restart' | 'key' | 'model'>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>('conversation');
  const [modelPicker, setModelPicker] = useState(false);
  const busyRef = useRef(false);

  const flashToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast(null), 1900);
  }, []);

  const refresh = useCallback(async () => {
    if (!id) return;
    try {
      const [detail, nextStats, modelOptions] = await Promise.all([
        getUserTask(id),
        getUserTaskStats(id).catch(() => ({ input_tokens: 0, output_tokens: 0, total_tokens: 0 }) as UserTaskStats),
        fetchGatewayModels(),
      ]);
      setTask(detail);
      setStats(nextStats);
      setModels(modelOptions);
      setError('');
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '加载失败');
    } finally {
      setLoading(false);
    }
  }, [id]);

  useEffect(() => { void refresh(); }, [refresh]);

  const isRunning = task?.status === 'pending' || task?.status === 'processing';
  useBackgroundPolling(refresh, POLL_INTERVAL, !!id && isRunning);

  const runAction = useCallback(async (label: string, fn: () => Promise<unknown>, success: string) => {
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(label as typeof busy);
    try {
      await fn();
      flashToast(success);
      await refresh();
    } catch (e) {
      Alert.alert('操作失败', e instanceof ApiError ? e.message : '请稍后重试');
    } finally {
      setBusy(null);
      busyRef.current = false;
    }
  }, [flashToast, refresh]);

  const onStop = useCallback(() => {
    if (!task || busyRef.current) return;
    Alert.alert('终止任务', `确定终止「${taskDisplayName(task)}」？`, [
      { text: '取消', style: 'cancel' },
      { text: '终止', style: 'destructive', onPress: () => void runAction('stop', () => stopUserTask(task.id), '已终止') },
    ]);
  }, [runAction, task]);

  const onRestart = useCallback(() => {
    if (!task || busyRef.current) return;
    Alert.alert('重启运行时', '请选择是否保留当前对话上下文。任务文件、MCP、Skill、插件和模型配置都会保留。', [
      { text: '取消', style: 'cancel' },
      {
        text: '清空上下文',
        style: 'destructive',
        onPress: () => void runAction('restart', () => restartUserTask(task.id, false), '运行时已重启，对话上下文已清空'),
      },
      {
        text: '保留上下文',
        onPress: () => void runAction('restart', () => restartUserTask(task.id, true), '运行时已重启'),
      },
    ]);
  }, [runAction, task]);

  const onDelete = useCallback(() => {
    if (!task || busyRef.current) return;
    Alert.alert('删除任务', `删除「${taskDisplayName(task)}」？此操作不可恢复。`, [
      { text: '取消', style: 'cancel' },
      { text: '删除', style: 'destructive', onPress: async () => {
        setBusy('delete');
        try { await deleteUserTask(task.id); router.back(); }
        catch (e) { Alert.alert('删除失败', e instanceof ApiError ? e.message : '请稍后重试'); setBusy(null); }
      } },
    ]);
  }, [router, task]);

  const onRotate = useCallback(() => {
    if (!task) return;
    void runAction('key', () => rotateUserTaskKey(task.id), 'Task Key 已轮换并下发运行时');
  }, [runAction, task]);

  const onDisable = useCallback(() => {
    if (!task) return;
    Alert.alert('停用 Task Key', '停用后任务运行时将无法继续鉴权，确定继续？', [
      { text: '取消', style: 'cancel' },
      { text: '停用', style: 'destructive', onPress: () => void runAction('key', () => disableUserTaskKey(task.id), 'Task Key 已停用') },
    ]);
  }, [runAction, task]);

  const onSwitchModel = useCallback((modelId: string) => {
    if (!task || busyRef.current || !modelId) return;
    void runAction('model', () => switchUserTaskModel(task.id, modelId), '模型已切换，下条消息生效');
  }, [runAction, task]);

  if (loading) {
    return <View style={{ flex: 1, backgroundColor: t.bg }}><LoadingView label="加载任务工作区…" /><GlassNav title="任务工作区" onBack={() => router.back()} /></View>;
  }
  if (error && !task) {
    return <View style={{ flex: 1, backgroundColor: t.bg }}><EmptyView title="加载失败" subtitle={error} icon="alert" /><GlassNav title="任务工作区" onBack={() => router.back()} /></View>;
  }

  const status = task?.status || 'pending';
  const interactive = status === 'processing' || status === 'pending';
  const runtimeOffline = !task?.node_session_id;

  return (
    <View style={{ flex: 1, backgroundColor: t.bg }}>
      <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={{ paddingHorizontal: spacing.pad, paddingTop: insets.top + 8, paddingBottom: 8, gap: 6, backgroundColor: t.bg2 }}>
        {TABS.map((tb) => {
          const on = tab === tb.key;
          const I = Icons[tb.icon] ?? Icons.sparkle;
          return (
            <Pressable key={tb.key} onPress={() => setTab(tb.key)} style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', gap: 5, paddingHorizontal: 12, height: 32, borderRadius: 16, backgroundColor: on ? t.ac : t.bg3 }, pressed && { opacity: 0.7 }]}>
              <I size={14} color={on ? t.acInk : t.tx2} sw={2} />
              <Text style={{ fontSize: 12.5, fontWeight: on ? '700' : '600', color: on ? t.acInk : t.tx2 }}>{tb.label}</Text>
            </Pressable>
          );
        })}
      </ScrollView>

      <View style={{ flex: 1 }}>
        {tab === 'conversation' && task ? <TaskConversationPanel task={task} onResult={() => void refresh()} /> : null}
        {tab === 'files' && task ? <TaskFilesPanel taskId={task.id} /> : null}
        {tab === 'logs' && task ? <TaskLogsPanel taskId={task.id} /> : null}
        {tab === 'terminal' && task ? <TaskTerminalPanel taskId={task.id} /> : null}
        {tab === 'settings' && task ? (
          <ScrollView contentContainerStyle={{ paddingHorizontal: spacing.pad, paddingTop: 14, paddingBottom: 40, gap: 12 }}>
            <View style={{ backgroundColor: t.bg2, borderRadius: 16, padding: 14, ...t.shCard }}>
              <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.4, marginBottom: 8 }}>概要</Text>
              <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 10 }}>
                <Text style={{ color: t.tx, fontSize: 13 }}>状态：{status}</Text>
                <Text style={{ color: t.tx, fontSize: 13 }}>工具：{task.provider}</Text>
                <Text style={{ color: t.tx, fontSize: 13 }}>节点：{task.node_id || '未绑定'}</Text>
                <Text style={{ color: t.tx, fontSize: 13 }}>模型：{task.models?.[0] || task.model_id || '默认'}</Text>
              </View>
              <Pressable onPress={() => setModelPicker(true)} disabled={!!busy || !models.length} style={({ pressed }) => [{ marginTop: 12, minHeight: 40, borderRadius: 11, backgroundColor: t.bg3, justifyContent: 'center', paddingHorizontal: 12, opacity: !models.length || busy ? 0.5 : 1 }, pressed && { opacity: 0.7 }]}>
                <Text style={{ color: t.acTx, fontSize: 12.5, fontWeight: '700' }}>{busy === 'model' ? '切换中…' : '切换当前模型'}</Text>
              </Pressable>
            </View>
            <View style={{ backgroundColor: t.bg2, borderRadius: 16, padding: 14, ...t.shCard }}>
              <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.4, marginBottom: 8 }}>Token 用量</Text>
              <Text style={{ color: t.tx, fontSize: 14 }}>{formatTokens(stats.total_tokens)} total · {formatTokens(stats.input_tokens)} input · {formatTokens(stats.output_tokens)} output</Text>
            </View>
            <TaskResourcePanel task={task} onChanged={() => void refresh()} />
            <View style={{ backgroundColor: t.bg2, borderRadius: 16, padding: 14, ...t.shCard }}>
              <Text style={{ fontSize: 12, fontWeight: '700', color: t.tx3, letterSpacing: 0.4, marginBottom: 8 }}>Task API Key</Text>
              <Text selectable style={{ color: t.tx, fontFamily: 'monospace', fontSize: 13 }}>{task.api_key?.key_masked || '未签发'}</Text>
              <View style={{ flexDirection: 'row', gap: 8, marginTop: 10 }}>
                <Pressable onPress={onRotate} disabled={!!busy} style={{ flex: 1, height: 42, borderRadius: 12, backgroundColor: t.bg3, alignItems: 'center', justifyContent: 'center', opacity: busy ? 0.5 : 1 }}><Text style={{ color: t.tx, fontWeight: '700' }}>轮换</Text></Pressable>
                <Pressable onPress={onDisable} disabled={!!busy} style={{ flex: 1, height: 42, borderRadius: 12, backgroundColor: t.red, alignItems: 'center', justifyContent: 'center', opacity: busy ? 0.5 : 1 }}><Text style={{ color: '#fff', fontWeight: '700' }}>停用</Text></Pressable>
              </View>
              <Text style={{ color: t.tx3, fontSize: 11, marginTop: 8 }}>轮换/停用只下发运行时凭据，不在界面展示明文。</Text>
            </View>
            {runtimeOffline ? <View style={{ backgroundColor: t.amberGhost, borderRadius: 13, padding: 12 }}><Text style={{ color: t.amber, fontSize: 12 }}>任务当前没有可用运行时，文件/终端/对话将不可用，重启任务后可恢复。</Text></View> : null}
          </ScrollView>
        ) : null}
      </View>

      <GlassNav title={taskDisplayName(task, '任务工作区')} onBack={() => router.back()} />

      <View style={{ position: 'absolute', left: 0, right: 0, bottom: 0, paddingHorizontal: spacing.pad, paddingTop: 12, paddingBottom: insets.bottom + 12, backgroundColor: t.bg, borderTopWidth: StyleSheet.hairlineWidth, borderColor: t.line, flexDirection: 'row', gap: 10 }}>
        <Pressable onPress={onRestart} disabled={!!busy} style={({ pressed }) => [{ flex: 1, height: 54, borderRadius: 18, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 7, backgroundColor: t.bg3 }, busy && { opacity: 0.4 }, pressed && !busy && { transform: [{ scale: 0.97 }] }]}>
          <Icons.refresh size={18} color={t.tx} sw={2.2} />
          <Text style={{ color: t.tx, fontSize: 15, fontWeight: '700' }}>{busy === 'restart' ? '重启中…' : '重启'}</Text>
        </Pressable>
        {interactive ? (
          <Pressable onPress={onStop} disabled={!!busy} style={({ pressed }) => [{ flex: 1, height: 54, borderRadius: 18, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 7, backgroundColor: t.amber }, busy && { opacity: 0.4 }, pressed && !busy && { transform: [{ scale: 0.97 }] }]}>
            <Icons.stop size={18} color="#fff" sw={2.2} />
            <Text style={{ color: '#fff', fontSize: 15, fontWeight: '700' }}>{busy === 'stop' ? '终止中…' : '终止任务'}</Text>
          </Pressable>
        ) : null}
        <Pressable onPress={onDelete} disabled={!!busy} style={({ pressed }) => [{ flex: 1, height: 54, borderRadius: 18, flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 7, backgroundColor: t.red }, busy && { opacity: 0.4 }, pressed && !busy && { transform: [{ scale: 0.97 }] }]}>
          <Icons.trash size={18} color="#fff" sw={2.2} />
          <Text style={{ color: '#fff', fontSize: 15, fontWeight: '700' }}>{busy === 'delete' ? '删除中…' : '删除任务'}</Text>
        </Pressable>
      </View>

      {toast ? <Toast text={toast} bottom={insets.bottom + 96} /> : null}
      <SearchableSelect
        visible={modelPicker}
        title="切换当前模型"
        options={models.map((m) => ({ value: m.value, label: m.label, sub: m.value }))}
        selected={task?.models?.[0] ? [task.models[0]] : []}
        onChange={(values) => { setModelPicker(false); if (values[0]) void onSwitchModel(values[0]); }}
        onClose={() => setModelPicker(false)}
        emptyText="没有可用模型"
      />
    </View>
  );
}
