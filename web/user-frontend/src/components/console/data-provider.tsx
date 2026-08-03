import { ConstsGitPlatform, ConstsOwnerType, type DomainGitIdentity, type DomainModel, type DomainProject, type DomainProjectTask, type DomainSubscriptionResp, type DomainUser } from '@/api/Api';
import { useAppRuntime } from '@/components/app-runtime-provider';
import { WechatMpBindDialog } from '@/components/console/wechat-mp-bind-dialog';
import type { NodeInfo } from '@/api/nodes';
import { IS_OFFLINE_EDITION } from '@/utils/edition';
import { apiRequest } from '@/utils/requestUtils';
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { toast } from 'sonner';
import { useTranslation } from 'react-i18next';

type CommonData = {
  user: DomainUser;
  reloadUser: () => Promise<DomainUser>;

  // The task runtime is now a chosen agent-compose node (hosts/images/VMs were
  // removed). ``nodes`` are the nodes the user's groups were granted, read-only.
  nodes: NodeInfo[];
  loadingNodes: boolean;
  nodesInited: boolean;
  reloadNodes: () => void;

  models: DomainModel[];
  loadingModels: boolean;
  reloadModels: () => void;

  identities: DomainGitIdentity[];
  loadingIdentities: boolean;
  reloadIdentities: () => void;

  balance: number;
  dailyTokenBalance: number;
  dailyTokenLimit: number;
  checkedInToday: boolean | null;
  loadingCheckinStatus: boolean;
  reloadCheckinStatus: () => void;
  reloadWallet: () => void;
  subscription: DomainSubscriptionResp | null;
  loadingSubscription: boolean;
  reloadSubscription: () => void;

  members: DomainUser[];
  loadingMembers: boolean;
  reloadMembers: () => void;

  projects: DomainProject[];
  loadingProjects: boolean;
  reloadProjects: () => void;

  /** Unlinked quick_start tasks for the empty project group in the sidebar. */
  unlinkedTasks: DomainProjectTask[];
  loadingUnlinkedTasks: boolean;
  reloadUnlinkedTasks: () => void;

  /** Recent tasks for the history group in the sidebar. */
  historicalTasks: DomainProjectTask[];
  loadingHistoricalTasks: boolean;
  reloadHistoricalTasks: () => void;
};

const DataContext = createContext<CommonData | null>(null);
const WECHAT_MP_BIND_DIALOG_SNOOZE_MS = 24 * 60 * 60 * 1000;
const WECHAT_MP_BIND_DIALOG_CLOSED_AT_PREFIX = "wechat_mp_bind_dialog_closed_at:";

function getWechatMpBindDialogStorageKey(user: DomainUser) {
  return `${WECHAT_MP_BIND_DIALOG_CLOSED_AT_PREFIX}${user.id || user.email || "anonymous"}`;
}

function isWechatMpBindDialogSnoozed(user: DomainUser) {
  if (typeof window === "undefined") {
    return false;
  }

  try {
    const key = getWechatMpBindDialogStorageKey(user);
    const closedAt = Number(window.localStorage.getItem(key));

    if (!Number.isFinite(closedAt) || closedAt <= 0) {
      window.localStorage.removeItem(key);
      return false;
    }

    if (Date.now() - closedAt < WECHAT_MP_BIND_DIALOG_SNOOZE_MS) {
      return true;
    }

    window.localStorage.removeItem(key);
    return false;
  } catch {
    return false;
  }
}

function recordWechatMpBindDialogClosed(user: DomainUser) {
  if (typeof window === "undefined") {
    return;
  }

  try {
    window.localStorage.setItem(getWechatMpBindDialogStorageKey(user), String(Date.now()));
  } catch {
    // Ignore storage failures. The dialog should still be closable.
  }
}

export const DataProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { t } = useTranslation();
  const { auth, reloadAuth, serverConfig } = useAppRuntime();
  const userInfo = auth.user || {};
  const [wechatMpBindDialogOpen, setWechatMpBindDialogOpen] = useState(false);
  const checkedWechatMpBindRef = useRef(false);
  const autoOpenedWechatMpBindDialogRef = useRef(false);

  const [nodes, setNodes] = useState<NodeInfo[]>([]);
  const [nodesInited, setNodesInited] = useState<boolean>(false);
  const [loadingNodes, setLoadingNodes] = useState(true);

  const [models, setModels] = useState<DomainModel[]>([]);
  const [loadingModels, setLoadingModels] = useState(true);

  const [identities, setIdentities] = useState<DomainGitIdentity[]>([]);
  const [loadingIdentities, setLoadingIdentities] = useState(true);

  const [balance, setBalance] = useState(0);
  const [dailyTokenBalance, setDailyTokenBalance] = useState(0);
  const [dailyTokenLimit, setDailyTokenLimit] = useState(0);
  const [checkedInToday, setCheckedInToday] = useState<boolean | null>(null);
  const [loadingCheckinStatus, setLoadingCheckinStatus] = useState(true);
  const [subscription, setSubscription] = useState<DomainSubscriptionResp | null>(null);
  const [loadingSubscription, setLoadingSubscription] = useState(true);
  
  const [members, setMembers] = useState<DomainUser[]>([]);
  const [loadingMembers, setLoadingMembers] = useState(true);

  const [projects, setProjects] = useState<DomainProject[]>([]);
  const [loadingProjects, setLoadingProjects] = useState(true);

  const [unlinkedTasks, setUnlinkedTasks] = useState<DomainProjectTask[]>([]);
  const [loadingUnlinkedTasks, setLoadingUnlinkedTasks] = useState(true);
  const [historicalTasks, setHistoricalTasks] = useState<DomainProjectTask[]>([]);
  const [loadingHistoricalTasks, setLoadingHistoricalTasks] = useState(true);

  const maybeOpenWechatMpBindDialog = useCallback((nextUser: DomainUser) => {
    if (IS_OFFLINE_EDITION || checkedWechatMpBindRef.current || serverConfig?.region !== "cn") {
      return;
    }

    checkedWechatMpBindRef.current = true;
    if (nextUser.wechat_mp_bound === true || isWechatMpBindDialogSnoozed(nextUser)) {
      return;
    }

    autoOpenedWechatMpBindDialogRef.current = true;
    setWechatMpBindDialogOpen(true);
  }, [serverConfig?.region]);

  const handleWechatMpBindDialogOpenChange = useCallback((open: boolean) => {
    setWechatMpBindDialogOpen(open);

    if (!open && autoOpenedWechatMpBindDialogRef.current) {
      recordWechatMpBindDialogClosed(userInfo);
      autoOpenedWechatMpBindDialogRef.current = false;
    }
  }, [userInfo]);

  const fetchUserInfo = useCallback(async () => {
    const nextAuth = await reloadAuth();
    const nextUser = nextAuth.user || {};
    maybeOpenWechatMpBindDialog(nextUser);
    return nextUser;
  }, [maybeOpenWechatMpBindDialog, reloadAuth]);

  const fetchNodes = useCallback(async () => {
    setLoadingNodes(true)
    await apiRequest('v1UsersNodesList', {}, [], (resp) => {
      if (resp.code === 0) {
        setNodes(resp.data?.nodes || [])
      } else {
        toast.error(t("consoleDataProvider.toast.fetchNodesFailed", { message: resp.message }))
      }
    })
    setTimeout(() => {
      setNodesInited(true)
      setLoadingNodes(false)
    }, 500)
  }, [t])

  const fetchModels = useCallback(async () => {
    setLoadingModels(true)
    await apiRequest('v1UsersModelsList', {}, [], (resp) => {
      if (resp.code === 0) {
        const modelsList = (resp.data?.models || []).filter((model: DomainModel) => (
          model.is_hidden !== true
        ));
        
        const sortedModels = [...modelsList].sort((a, b) => {
        const getOwnerTypePriority = (type?: ConstsOwnerType): number => {
            if (type === ConstsOwnerType.OwnerTypePrivate) return 1;
            if (type === ConstsOwnerType.OwnerTypeTeam) return 2;
            if (type === ConstsOwnerType.OwnerTypePublic) return 0;
            return 3;
        };
        
        const priorityA = getOwnerTypePriority(a.owner?.type);
        const priorityB = getOwnerTypePriority(b.owner?.type);
        
        if (priorityA !== priorityB) {
            return priorityA - priorityB;
        }
        
        const nameA = a.model || t("consoleDataProvider.fallback.unknownModel");
        const nameB = b.model || t("consoleDataProvider.fallback.unknownModel");
        return nameA.localeCompare(nameB);
        });
        setModels(sortedModels);
      } else {
        toast.error(t("consoleDataProvider.toast.fetchModelsFailed", { message: resp.message }))
      }
    });
    setTimeout(() => {
      setLoadingModels(false)
    }, 500)
  }, [t])

  const fetchIdentities = useCallback(() => {
    setLoadingIdentities(true)
    apiRequest('v1UsersGitIdentitiesList', {}, [], (resp) => {
      if (resp.code === 0) {
        const list = resp.data || [];
        setIdentities(list.filter((i: DomainGitIdentity) => i.platform !== ConstsGitPlatform.GitPlatformInternal));
      } else {
        toast.error(t("consoleDataProvider.toast.fetchIdentitiesFailed", { message: resp.message }))
      }
    })
    setTimeout(() => {
      setLoadingIdentities(false)
    }, 500)
  }, [t])

  const fetchWallet = useCallback(() => {
    if (IS_OFFLINE_EDITION) {
      return;
    }

    apiRequest('v1UsersWalletList', {}, [], (resp) => {
      if (resp.code === 0) {
        setBalance((resp.data?.balance || 0) / 1000);
        setDailyTokenBalance(resp.data?.daily_token_balance || 0);
        setDailyTokenLimit(resp.data?.daily_token_limit || 0);
      } else {
        toast.error(t("consoleDataProvider.toast.fetchBalanceFailed", { message: resp.message }));
      }
    })
  }, [t])

  const fetchCheckinStatus = useCallback(async (showLoading = true) => {
    if (IS_OFFLINE_EDITION) {
      setCheckedInToday(null)
      setLoadingCheckinStatus(false)
      return
    }

    if (showLoading) {
      setLoadingCheckinStatus(true)
    }

    await apiRequest(
      'v1UsersWalletCheckinList',
      {},
      [],
      (resp) => {
        setCheckedInToday(resp.data?.checked_in === true)
        if (showLoading) {
          setLoadingCheckinStatus(false)
        }
      },
      () => {
        setCheckedInToday(null)
        if (showLoading) {
          setLoadingCheckinStatus(false)
        }
      },
    )
  }, [])

  const fetchSubscription = useCallback(async (showLoading = true) => {
    if (showLoading) {
      setLoadingSubscription(true)
    }
    await apiRequest('v1UsersSubscriptionList', {}, [], (resp) => {
      if (resp.code === 0) {
        setSubscription(resp.data || null)
      } else {
        toast.error(t("consoleDataProvider.toast.fetchSubscriptionFailed", { message: resp.message }))
      }
    }, () => {
      if (showLoading) {
        setLoadingSubscription(false)
      }
    })
    if (showLoading) {
      setLoadingSubscription(false)
    }
  }, [t])

  const fetchMembers = useCallback(async () => {
    setLoadingMembers(true)
    await apiRequest('v1UsersMembersList', {}, [], (resp) => {
      if (resp.code === 0) {
        setMembers(resp.data || [])
      } else {
        toast.error(t("consoleDataProvider.toast.fetchMembersFailed", { message: resp.message }))
      }
    })
    setLoadingMembers(false)
  }, [t])

  const fetchProjects = useCallback(async () => {
    setLoadingProjects(true)

    await apiRequest('v1UsersProjectsList', {}, [], (resp) => {
      if (resp.code === 0) {
        setProjects(resp.data?.projects || [])
      } else {
        toast.error(t("consoleDataProvider.toast.fetchProjectsFailed", { message: resp.message }))
      }
    })

    setLoadingProjects(false)
  }, [t])

  const UNLINKED_TASKS_LIMIT = 5
  const UNLINKED_TASKS_FETCH_SIZE = 50
  const UNLINKED_TASKS_STATUS = "pending,processing"
  const HISTORICAL_TASKS_LIMIT = 5
  const HISTORICAL_TASKS_FETCH_SIZE = 50
  const HISTORICAL_TASKS_STATUS = "error,finished"

  const fetchUnlinkedTasks = useCallback(async () => {
    setLoadingUnlinkedTasks(true)
    await apiRequest('v1UsersTasksList', { page: 1, size: UNLINKED_TASKS_FETCH_SIZE, quick_start: true, status: UNLINKED_TASKS_STATUS }, [], (resp) => {
      if (resp.code === 0) {
        const allTasks = resp.data?.tasks || []
        const unlinked = allTasks
          .sort((a: DomainProjectTask, b: DomainProjectTask) => (b.created_at || 0) - (a.created_at || 0))
          .slice(0, UNLINKED_TASKS_LIMIT)
        setUnlinkedTasks(unlinked)
      }
      setLoadingUnlinkedTasks(false)
    }, () => setLoadingUnlinkedTasks(false))
  }, [])

  const fetchHistoricalTasks = useCallback(async () => {
    setLoadingHistoricalTasks(true)
    await apiRequest('v1UsersTasksList', { page: 1, size: HISTORICAL_TASKS_FETCH_SIZE, status: HISTORICAL_TASKS_STATUS }, [], (resp) => {
      if (resp.code === 0) {
        const allTasks = resp.data?.tasks || []
        const recentTasks = allTasks
          .sort((a: DomainProjectTask, b: DomainProjectTask) => (b.created_at || 0) - (a.created_at || 0))
          .slice(0, HISTORICAL_TASKS_LIMIT)
        setHistoricalTasks(recentTasks)
      }
      setLoadingHistoricalTasks(false)
    }, () => setLoadingHistoricalTasks(false))
  }, [])

  const reloadCheckinStatus = useCallback(() => {
    void fetchCheckinStatus()
  }, [fetchCheckinStatus])

  useEffect(() => {
    fetchNodes();
    fetchModels();
    fetchIdentities();
    fetchWallet();
    void fetchCheckinStatus();
    void fetchSubscription();
    void fetchMembers();
    void fetchProjects();
    void fetchUnlinkedTasks();
    void fetchHistoricalTasks();
  }, [
    fetchCheckinStatus,
    fetchHistoricalTasks,
    fetchIdentities,
    fetchMembers,
    fetchModels,
    fetchNodes,
    fetchProjects,
    fetchSubscription,
    fetchUnlinkedTasks,
    fetchWallet,
  ]);

  useEffect(() => {
    if (auth.status === "authenticated" && auth.user) {
      maybeOpenWechatMpBindDialog(auth.user);
    }
  }, [auth.status, auth.user, maybeOpenWechatMpBindDialog]);

  useEffect(() => {
    const timer = window.setInterval(() => {
      fetchWallet();
      void fetchCheckinStatus(false);
      void fetchSubscription(false);
    }, 30 * 1000);

    return () => {
      window.clearInterval(timer);
    };
  }, [fetchCheckinStatus, fetchSubscription, fetchWallet]);

  const contextValue = useMemo<CommonData>(() => ({
    user: userInfo,
    reloadUser: fetchUserInfo,

    nodes: nodes,
    loadingNodes: loadingNodes,
    nodesInited: nodesInited,
    reloadNodes: fetchNodes,

    models: models,
    loadingModels: loadingModels,
    reloadModels: fetchModels,

    identities: identities,
    loadingIdentities: loadingIdentities,
    reloadIdentities: fetchIdentities,

    balance: balance,
    dailyTokenBalance: dailyTokenBalance,
    dailyTokenLimit: dailyTokenLimit,
    checkedInToday: checkedInToday,
    loadingCheckinStatus: loadingCheckinStatus,
    reloadCheckinStatus,
    reloadWallet: fetchWallet,
    subscription: subscription,
    loadingSubscription: loadingSubscription,
    reloadSubscription: fetchSubscription,

    members: members,
    loadingMembers: loadingMembers,
    reloadMembers: fetchMembers,

    projects: projects,
    loadingProjects: loadingProjects,
    reloadProjects: fetchProjects,

    unlinkedTasks: unlinkedTasks,
    loadingUnlinkedTasks: loadingUnlinkedTasks,
    reloadUnlinkedTasks: fetchUnlinkedTasks,

    historicalTasks: historicalTasks,
    loadingHistoricalTasks: loadingHistoricalTasks,
    reloadHistoricalTasks: fetchHistoricalTasks,
  }), [
    balance,
    checkedInToday,
    dailyTokenBalance,
    dailyTokenLimit,
    fetchHistoricalTasks,
    fetchIdentities,
    fetchMembers,
    fetchModels,
    fetchNodes,
    fetchProjects,
    fetchSubscription,
    fetchUnlinkedTasks,
    fetchUserInfo,
    fetchWallet,
    historicalTasks,
    identities,
    loadingCheckinStatus,
    loadingHistoricalTasks,
    loadingIdentities,
    loadingMembers,
    loadingModels,
    loadingNodes,
    loadingProjects,
    loadingSubscription,
    loadingUnlinkedTasks,
    members,
    models,
    nodes,
    nodesInited,
    projects,
    reloadCheckinStatus,
    subscription,
    unlinkedTasks,
    userInfo,
  ])

  return (
    <>
      <DataContext.Provider value={contextValue}>
        {children}
      </DataContext.Provider>
      <WechatMpBindDialog
        open={wechatMpBindDialogOpen}
        onOpenChange={handleWechatMpBindDialogOpenChange}
      />
    </>
  );
};

export const useCommonData = () => {
  const ctx = useContext(DataContext);
  if (!ctx) throw new Error('useCommonData must be used within DataProvider');
  return ctx;
};
