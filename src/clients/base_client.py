from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import List, Optional, Tuple, Union


class BasePanClient(ABC):
    """
    网盘客户端统一抽象基类。
    所有网盘客户端（百度、夸克、阿里、UC、迅雷等）均需实现该接口。
    """

    distribution_file_receipt_version = 1
    distribution_result_receipt_version = 1

    def begin_transfer_trace(self):
        """Worker-only evidence; adapters opt in after marking every first write."""
        self._distribution_trace_enabled = True
        self.distribution_mutation_started = False

    def _begin_transfer_mutation(self):
        if getattr(self, "_distribution_trace_enabled", False):
            recorder = getattr(self, "_distribution_file_recorder", None)
            if recorder is not None:
                recorder("intent", None)
            self.distribution_mutation_started = True

    @contextmanager
    def _transfer_file_receipts(self, recorder):
        previous = getattr(self, "_distribution_file_recorder", None)
        self._distribution_file_recorder = recorder
        try:
            yield
        finally:
            self._distribution_file_recorder = previous

    def _record_transfer_files(self, files, *, kind="id", provenance="provider_response", name=""):
        recorder = getattr(self, "_distribution_file_recorder", None)
        if getattr(self, "_distribution_trace_enabled", False) and recorder is not None:
            recorder("files", files, kind=kind, provenance=provenance, name=name or "")

    @contextmanager
    def _transfer_result_receipt(self, recorder):
        previous = getattr(self, "_distribution_result_recorder", None)
        self._distribution_result_recorder = recorder
        try:
            yield
        finally:
            self._distribution_result_recorder = previous

    def _completed_transfer_result(self, file_id, name, share_link):
        """Persist an authenticated completed result before returning to the worker.

        A missing/partial response is not a completed result. Existing direct
        callers keep their tuple contract and never gain implicit DB writes.
        """
        result = (file_id, name, share_link)
        recorder = getattr(self, "_distribution_result_recorder", None)
        if getattr(self, "_distribution_trace_enabled", False) and recorder is not None and file_id and share_link:
            recorder(result)
        return result

    @contextmanager
    def _transfer_checkpoints(self, recorder):
        previous = getattr(self, "_distribution_checkpoint_recorder", None)
        self._distribution_checkpoint_recorder = recorder
        try:
            yield
        finally:
            self._distribution_checkpoint_recorder = previous

    def _checkpoint_transfer(self, phase, task_id, *, file_ids=None, name="", share_id=None):
        recorder = getattr(self, "_distribution_checkpoint_recorder", None)
        if getattr(self, "_distribution_trace_enabled", False) and recorder is not None:
            # Persistence failures must stop this transfer before its next step.
            recorder(phase, {"task_id": task_id, "file_ids": file_ids,
                             "name": name or "", "share_id": share_id})

    @abstractmethod
    def store(
        self, share_url: str, to_pdir_path: str = "/"
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        转存指定的网盘分享链接，并在个人网盘中生成新分享链接。

        :param share_url: 他人分享的网盘 URL
        :param to_pdir_path: 转存的目标网盘目录路径，默认为根目录 '/'
        :return: (file_id, file_name, new_share_url) 三元组，转存失败时相应项为 None
        """
        pass

    @abstractmethod
    def del_file(self, file_ids: Union[str, List[str]]) -> bool:
        """
        从个人网盘中删除指定的文件或目录。

        :param file_ids: 单个文件 ID/路径，或文件 ID/路径列表
        :return: 删除成功返回 True，失败返回 False
        """
        pass

    def delete_file(self, file_ids: Union[str, List[str]]) -> bool:
        """del_file 的规范命名别名"""
        return self.del_file(file_ids)

    def transfer_and_share(
        self, share_url: str, to_pdir_path: str = "/"
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """store 的规范命名别名"""
        return self.store(share_url, to_pdir_path=to_pdir_path)

    def get_or_create_dir(self, dir_name: str, parent_id: str = "0") -> str:
        """
        获取指定名称的文件夹 ID 或路径，若不存在则自动新建。
        各网盘客户端可重写此方法。默认返回传入的 parent_id。
        """
        return parent_id

    def add_ad(self, dir_id_or_path: str, ad_share_url: Optional[str] = None) -> bool:
        """
        向指定的转存目标目录/文件夹植入个人自定义引流文件。
        各网盘客户端可重写此方法。默认未实现返回 False。
        """
        return False

    def get_user_and_space_info(self) -> dict:
        """
        探测账号有效性并获取用户信息与空间容量配额。
        :return: 包含 username, total_space_bytes, used_space_bytes, vip_status 等的字典。
        """
        return {
            "username": "",
            "total_space_bytes": 0,
            "used_space_bytes": 0,
            "vip_status": 0,
        }

