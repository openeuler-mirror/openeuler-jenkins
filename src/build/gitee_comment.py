# -*- coding: utf-8 -*-
"""
# **********************************************************************************
# Copyright (c) Huawei Technologies Co., Ltd. 2020-2026. All rights reserved.
# [openeuler-jenkins] is licensed under the Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.
# Author: 
# Create: 2020-09-23
# Description: comment pr with build result 
# **********************************************************************************
"""

import os
import glob
import re
import stat
import sys
import logging.config
import json
import argparse
import warnings
from dataclasses import dataclass
from html import escape as html_escape

import yaml
from yaml.error import YAMLError
from src.ac.framework.ac import resolve_jenkins_api_token, resolve_tokens
from src.ac.framework.ac_result import ACResult, SUCCESS, FAILED
from src.proxy.atomgit_proxy import AtomgitProxy
from src.proxy.gitee_proxy import GiteeProxy
from src.proxy.github_proxy import GithubProxy
from src.proxy.jenkins_proxy import JenkinsProxy
from src.utils.dist_dataset import DistDataset


def build_code_proxy(platform, owner, repo, cli_token=None):
    """
    按平台与拆分 token 构造代码平台 proxy

    :param platform: gitcode / gitee / github
    :param owner: 仓库 owner
    :param repo: 仓库名
    :param cli_token: 本地调试 -t；传入时读写双通
    :return: proxy 实例
    """
    read_token, write_token = resolve_tokens(platform, cli_token)
    if platform == "github":
        return GithubProxy(owner, repo, read_token=read_token, write_token=write_token)
    if platform == "gitee":
        # GiteeProxy 已不再使用，保持单 token 签名
        return GiteeProxy(owner, repo, write_token or read_token)
    return AtomgitProxy(owner, repo, read_token=read_token, write_token=write_token)


def build_jenkins_proxy(base_url, user, cli_token=None):
    """
    构造 JenkinsProxy：JENKINS_API_TOKEN 优先，-j 仅本地调试

    :param base_url: Jenkins 地址
    :param user: Jenkins 用户
    :param cli_token: --jenkins-api-token 参数
    :return: JenkinsProxy 实例
    """
    return JenkinsProxy(base_url, user, resolve_jenkins_api_token(cli_token))


@dataclass
class TableRowData:
    """HTML table row data for build check results."""
    name: str
    detail: str
    icon: str
    status: str
    href: str
    build_no: str
    hashtag: bool = True
    rowspan: int = 1


class Comment(object):
    """
    comments process
    """

    def __init__(self, pr, jenkins_proxy=None, *check_item_comment_files):
        """
        :param pr: pull request number
        :param jenkins_proxy: JenkinsProxy object（可选，无 Jenkins 环境时传 None，见 set_compile_build）
        """
        self._pr = pr
        self._check_item_comment_files = check_item_comment_files
        self._compile_builds = []
        self._missing_arches = []
        self._aborted_arches = []
        self._trigger_builds = []
        self._get_upstream_builds(jenkins_proxy)
        self._get_compile_builds(jenkins_proxy)
        self.ac_result = {}
        self.compare_package_result = {}
        self.check_item_result = {}
        self.check_install_result = True
        self.check_license_result = True
        self._issue_flag = "__cmp_pkg_issue__"

    @staticmethod
    def _get_rpm_name(rpm):
        """
        返回rpm包名称
        :param rpm:
        :return:
        """
        rpm_name = re.match(r"^(.+)-.+-.+", rpm)

        if rpm_name:
            return rpm_name.group(1)
        else:
            logger.error(f"Prase rpm name error: {rpm}")
            return rpm

    @staticmethod
    def _get_dict(key_list, data):
        """
        获取字典value
        :param key_list: key列表
        :param data: 字典
        :return:
        """
        value = data
        for key in key_list:
            if value and isinstance(value, dict):
                value = value.get(key)
            else:
                return None
        return value

    @staticmethod
    def _match(name, comment_file, arch=None):
        """
        判断 comment 文件是否属于该构建，返回 (是否匹配, 规范化架构名)。

        :param name: 构建标识（GitCode Action 场景为显式 arch；Jenkins 场景为 job name）
        :param comment_file: comment 文件名（内含 arch 片段，如 foo_aarch64_64k_comment）
        :param arch: 显式架构名（GitCode Action 场景注入；Jenkins 场景为 None，从 name 解析）
        """
        arch_name = arch or ""
        if not arch_name:
            # Jenkins 场景：从 job name 解析架构
            if "aarch64" in name:
                arch_name = "aarch64_64k" if "64k" in name else "aarch64"
            elif "x86-64" in name:
                arch_name = "x86_64"
            elif "riscv64" in name:
                arch_name = "riscv64"
            else:
                return False, ""

        # 64k variant cross-check：一边有 64k 一边没有则不匹配
        if ("64k" in arch_name) != ("64k" in comment_file):
            return False, ""
        # 基础架构校验：arch 与文件名须一致（防止多文件场景下错配到其他架构的文件）
        base_arch = arch_name.replace("-", "_").split("_64k")[0]
        if base_arch not in comment_file.replace("-", "_"):
            return False, ""
        return True, arch_name

    @staticmethod
    def _comment_file_is_fresh(comment_file, build):
        """
        判断 Jenkins 场景的 comment 文件是否为本次构建上传（防历史残留）。
        :param comment_file: comment 文件本地路径
        :param build: Jenkins 构建信息（含 timestamp，epoch 毫秒）
        :return: True 表示本次构建上传，可读取；False 按残留处理
        """
        build_ts = build.get("timestamp")
        if not build_ts:
            return False
        try:
            file_mtime = os.path.getmtime(comment_file)
        except OSError:
            return False
        # 300s 容忍文件服务器与 Jenkins 的时钟偏移，宁可保守漏判也不误信残留
        return file_mtime >= build_ts / 1000.0 - 300

    @staticmethod
    def _filter_focus_on_rpms(content):
        filter_result = {}
        map_rpm_level = content.get("rpm level")
        focus_on_rpm_level = ["level0", "level1", "level2"]
        for cmp_type, details in content.get("compare_details", {}).items():
            for detail in details:
                if isinstance(detail, dict):
                    if detail.get("RPM Level") not in focus_on_rpm_level:
                        continue
                    filter_result.setdefault(cmp_type, []).append(detail)
                elif isinstance(detail, str):
                    if map_rpm_level.get(detail) not in focus_on_rpm_level:
                        continue
                    filter_result.setdefault(cmp_type, []).append(detail)

        return filter_result, map_rpm_level

    @staticmethod
    def _get_filter_cmp_details(summary_details, detail_content):
        recomponent_detail = {}
        compare_details = detail_content.get("compare_details")
        for cmp_type, cmp_details in summary_details.items():
            if cmp_type == "add_rpms":
                recomponent_detail.setdefault("more_details", compare_details["more"].get("more_details"))
            elif cmp_type == "delete_rpms":
                recomponent_detail.setdefault("less_details", compare_details["less"].get("less_details"))
            else:
                recomponent_detail.setdefault("diff_details", {})
                for rpm in cmp_details:
                    recomponent_detail["diff_details"].setdefault(rpm, compare_details["diff"]["diff_details"].get(rpm))

        return recomponent_detail

    @staticmethod
    def _combine_issue_html(comments, detail_comments, commit_id):
        comments_html = ["请maintainer关注以下接口变更差异，check是否合理并解释评论：\n",
                         "<table> <tr><th>Arch Name</th> <th>Check Items</th> <th>Rpm Name</th> <th>Rpm Level</th> "
                         "<th>Check Result</th> </tr>",
                         "</table>",
                         f"\nCheck Diff Report Info(commit id: {commit_id}):\n"
                         ]
        details_title = ["<table> <tr><th>Arch</th> <th>接口变更报告</th> <th>Details</th> </tr>",
                         "</table>",
                         "\n#注：接口变更报告中仅展示部分差异详情,可点击下方......日志链接或details文件服务器链接中json报告查看"
                         "完整差异信息"
                         ]
        if not comments:
            return ""
        comments_html.insert(2, "".join(comments))
        if detail_comments:
            details_title.insert(1, "".join(detail_comments))
            comments_html.extend(details_title)
        html_str = "".join(comments_html)

        return html_str

    @staticmethod
    def get_target_milestone_id(atomgit_proxy, branch):
        """
        获取pr提交分支对应的milestone id
        @committer
        :param atomgit_proxy:
        :param branch: pr branch名称
        :return:
        """
        title = branch + '-whole'
        milestones = atomgit_proxy.get_milestone_id()
        for milestone_info in milestones:
            query_title = milestone_info['title']
            if query_title == title:
                return milestone_info['id']

        return False

    def comment_build(self, atomgit_proxy):
        """
        构建结果
        :param jenkins_proxy:
        :param atomgit_proxy:
        :return:
        """
        comments = self._comment_build_html_format()

        acl = self.get_acl()
        for item in acl:
            if item.get("name") == "check_lfsconfig" and item.get("result") == 2:
                comments.append(
                    '<p>LFS配置文件有错误，请参考文档的要求进行修复： '
                    '<a href="https://atomgit.com/openeuler/community/blob/master/zh/contributors/git-lfs.md">'
                    'git-lfs.md</a></p>'
                )
                break

        atomgit_proxy.comment_pr(self._pr, "\n".join(comments))

        # AI 智能摘要（独立评论，失败不影响主流程）
        self._comment_ai_summary(atomgit_proxy, acl)

        return "\n".join(comments)

    def _comment_ai_summary(self, atomgit_proxy, acl):
        """
        AI 智能摘要：调用 LLM 对门禁结果生成自然语言分析。
        作为独立评论发布，任何异常只记录 warning 日志，不影响门禁主流程。
        """
        try:
            if not acl:
                logger.info("[AI] acl is empty, skip ai summary")
                return

            # 有失败或警告项时才需要 AI 摘要（SUCCESS=0, EXCLUDE=3 视为通过）
            has_issues = any(item.get("result", 0) in (1, 2) for item in acl)
            if not has_issues:
                logger.info("[AI] all checks passed or excluded, skip ai summary")
                return

            logger.info("[AI] checks not all passed, preparing ai summary")

            from src.ac.common.ai_summary import AISummarizer, load_ai_config
            from src.proxy.llm_proxy import LLMProxy

            config = load_ai_config()
            if not config.get("enabled"):
                logger.info("[AI] ai summary is disabled in config, skip")
                return

            llm = LLMProxy(**config["llm"])
            summarizer = AISummarizer(llm)

            pr_context = {
                "repo": os.environ.get("REPO", ""),
                "branch": os.environ.get("TARGET_BRANCH", ""),
            }

            logger.info("[AI] calling LLM for ai summary")
            success, summary = summarizer.summarize(acl, pr_context)
            if success and summary:
                ai_comment = "**PR门禁 AI 智能分析（仅供参考）**\n\n" + summary
                logger.info("[AI] ai summary generated, posting comment")
                atomgit_proxy.comment_pr(self._pr, ai_comment)
            else:
                logger.warning("[AI] LLM call failed or returned empty, skip comment")

        except Exception as e:
            logger.warning("[AI] AI summary failed (non-critical): %s", e)

    def comment_compare_package_details(self, atomgit_proxy, check_result_file, tbranch):
        """
        compare package结果上报

        :param atomgit_proxy:
        :param check_result_file:
        :param tbranch:
        :return:
        """
        comments = self._comment_of_compare_package_details(check_result_file, tbranch)
        if not comments:
            # 空内容直接评论会被 API 拒绝（400: body is null），跳过
            logger.info("compare comment content is empty, skip commenting")
            return ""
        atomgit_proxy.comment_pr(self._pr, "\n".join(comments))

        return "\n".join(comments)

    def submit_compare_package_details_issue(self, gp, check_result_file, detail_result_file, detail_url, pr_id):
        """
        compare package结果提交issue

        :param gp: gitee/gitcode/github proxy object
        :param check_result_file: prase check result files(aarch64, x86_64)
        :param detail_result_file: json result of compare packages details(aarch64, x86_64)
        :param detail_url: file server url
        :param pr_id: pr id
        :return:
        """
        details_files = detail_result_file.split(",")
        pr_data, other_info = self.get_target_pr_data(gp, pr_id)
        branch = other_info.get('branch', '')
        milestone_id = self.get_target_milestone_id(gp, branch)
        commit_id = other_info.get('commit_id', '')
        if milestone_id:
            pr_data.setdefault('milestone', milestone_id)
            issue_num = self.get_target_issue_num(gp, pr_id)
            comments = self._comment_of_compare_package_issue(check_result_file, details_files, detail_url, commit_id)
            logger.info("Show issue data: title=%s, issue num: %s", pr_data.get("title"), issue_num)
            if not issue_num:
                logger.info(f"the first time submit issue,comment: {comments}")
                if comments:
                    pr_data.setdefault("body", comments)
                    cresp = gp.create_issue(gp._owner, pr_data)
                    if not cresp:
                        logger.error(f'Pr {pr_id} compare package diff create issue failed')
            else:
                if not comments:
                    comments = "Update! Compare Package检测无差异, maintainer可以关闭此issue."
                logger.info(f"update the issue {issue_num},comment: {comments}")
                pr_data.setdefault("body", comments)
                uresp = gp.update_issue(gp._owner, pr_data, issue_num)
                if not uresp:
                    logger.error(f'Pr {pr_id} compare package diff update issue {issue_num} failed')
        else:
            logger.info(f"Not found the branch {branch} related milestone")

    def comment_at(self, committer, atomgit_proxy):
        """
        通知committer
        @committer
        :param committer:
        :param atomgit_proxy:
        :return:
        """
        atomgit_proxy.comment_pr(self._pr, "@{}".format(committer))

    def get_target_pr_data(self, gp, pr_id):
        """
        组装issue data信息
        @committer
        :param gp:
        :param pr_id: pr id
        :return:
        """
        other_info = {}
        issue_data = {
            "owner": gp._owner,
            "repo": gp._repo,
            "issue_type": "缺陷"
        }
        pr_data = gp.get_pr_info(pr_id)
        if pr_data:
            issue_data.setdefault("title", pr_data["title"] + self._issue_flag + str(pr_id))
            issue_data.setdefault("assignee", pr_data["user"]["login"])
            other_info.setdefault("branch", pr_data["base"]["label"])
            other_info.setdefault("commit_id", pr_data["head"]["sha"][:6])

        return issue_data, other_info

    def get_target_issue_num(self, gt, pr_id):
        """
        判断是否该pr接口变更差异信息已提交issue
        @committer
        :param gt:
        :param pr_id: pr id
        :return: issue num
        """
        issues_info = gt.get_all_issues_data()
        for issue in issues_info:
            user_id = issue["user"]["id"]
            issue_flag = self._issue_flag + str(pr_id)
            if issue["title"].endswith(issue_flag) and user_id == 5329419:
                return issue["number"]

        return False

    def check_build_result(self):
        """
        build result check
        :return:
        """
        # Aborted or not-triggered jobs cause FAILED
        if self._missing_arches + self._aborted_arches:
            logger.warning("build result: FAILED due to missing/aborted jobs "
                           "(missing=%s, aborted=%s)",
                           self._missing_arches, self._aborted_arches)
            return FAILED

        build_result = sum([ACResult.get_instance(build["result"])
                            for build in self._compile_builds
                            if build and build.get("url")], SUCCESS)
        return build_result

    def check_ac_result(self):
        """
        ac result check
        :return:
        """
        acl = self.get_acl()

        for index, item in enumerate(acl):
            if item["result"] == 2:
                return False

        return True

    @staticmethod
    def get_acl():
        """
        get_acl
        :return:
        """
        acl = {}
        if "ACL" not in os.environ:
            logger.debug("no ac check")
            return acl

        try:
            acl = json.loads(os.environ["ACL"], strict=False)
            logger.debug("ac result: %s", acl)
        except ValueError:
            logger.exception("invalid ac result format")
        return acl

    def set_compile_build(self, url, number, result, arch):
        """
        直接注入单条编译构建结果（GitCode Action 场景，替代 Jenkins 查询）。
        每个 build job 对应一个架构、一次构建，结果已知。

        :param url: 本 build job 流水线链接（Build Details 跳转）
        :param number: Action 执行编号（链接显示 #N）
        :param result: 构建结果（如 "SUCCESS"/"FAILURE"）
        :param arch: 编译架构（x86_64 / aarch64 / aarch64_64k / riscv64）
        """
        self._compile_builds.append({
            "url": url,
            "number": number,
            "result": result,
            "arch": arch,
        })

    def _get_compile_builds(self, jenkins_proxy):
        # 这个环境变量由comment的Jenkins工程传下来
        if not jenkins_proxy or "ARCH_BUILD_INFO" not in os.environ:
            return
        compile_builds_info = os.environ.get("ARCH_BUILD_INFO")
        logger.info("get compile builds info: {}".format(compile_builds_info))
        for info in compile_builds_info.split("\n"):
            info = info.strip()
            logger.info("get compile build info: {}".format(info))
            compile_build = jenkins_proxy.get_build_info(info.split(",")[0], info.split(",")[1])
            self._compile_builds.append(compile_build)
        logger.info("self._compile_builds is: {}".format(self._compile_builds))

        self._discover_and_complete_builds(jenkins_proxy)

    def _get_upstream_builds(self, jenkins_proxy):
        """
        get upstream builds
        :param jenkins_proxy:
        :return:
        """
        base_job_name = os.environ.get("JOB_NAME")
        base_build_id = os.environ.get("BUILD_ID")
        if not jenkins_proxy or not base_job_name or not base_build_id:
            return
        base_build_id = int(base_build_id)
        logger.info("base_job_name: %s, base_build_id: %s", base_job_name, base_build_id)
        base_build = jenkins_proxy.get_build_info(base_job_name, base_build_id)
        self._trigger_builds = jenkins_proxy.get_upstream_builds(base_build)

    @staticmethod
    def _parse_arch_from_url(project_url):
        """
        从 job URL 中解析架构标识，映射关系与 _comment_of_check_item 保持一致：
        x86-64(目录) -> x86_64(展示)，aarch64+64k -> aarch64_64k。
        :param project_url: job url, e.g. https://ci.openeuler.openatom.cn/job/x86-64/job/foo/
        :return: "x86_64" / "aarch64_64k" / "aarch64" / "riscv64" / None（非 arch 构建任务返回 None）
        """
        if "x86-64" in project_url or "x86_64" in project_url:
            return "x86_64"
        if "64k" in project_url and "aarch64" in project_url:
            return "aarch64_64k"
        if "aarch64" in project_url:
            return "aarch64"
        if "riscv64" in project_url:
            return "riscv64"
        return None

    @staticmethod
    def _parse_job_label_from_url(project_url, project_name=""):
        """
        从 job URL 中解析任务标签（用于评论显示和追踪）。
        arch 构建任务返回架构名；其他任务（如 pre-commit）返回 job path 中的标识。
        :param project_url: job url
        :param project_name: Jenkins downstreamProjects 中的 name 字段
        :return: 标签字符串，如 "x86_64" / "aarch64" / "pre-commit"
        """
        arch = Comment._parse_arch_from_url(project_url)
        if arch:
            return arch
        job_path = JenkinsProxy.get_job_path_from_job_url(project_url)
        parts = [p for p in job_path.split("/") if p]
        if len(parts) >= 2:
            return parts[-2]
        if parts:
            return project_name or parts[-1]
        return job_path

    @staticmethod
    def _find_build_by_upstream(jenkins_proxy, arch_job_path, trigger_job_path, trigger_build_no,
                                trigger_timestamp=None):
        """
        在 arch_job_path 的构建中查找由指定 trigger build 触发的那次构建。
        从新到旧遍历：目标构建必然在 trigger 启动之后才开始，提供了 trigger_timestamp 时
        遇到早于 trigger 启动时间的构建即可终止；trigger_timestamp 为空时全量扫描。
        :param trigger_timestamp: trigger build 启动时间戳（毫秒），None 时全量扫描
        :return: build_info dict or None if not found
        """
        arch_job_info = jenkins_proxy.get_job_info(arch_job_path)
        if not arch_job_info:
            return None

        if trigger_timestamp:
            scan_mode = "time-bounded scan, trigger start ts={}".format(trigger_timestamp)
        else:
            scan_mode = "full scan, trigger start timestamp missing"
        logger.info("finding build of %s triggered by %s #%s, %s",
                    arch_job_path, trigger_job_path, trigger_build_no, scan_mode)

        scanned = []
        for build_summary in arch_job_info.get("builds", []):
            build_no = build_summary["number"]
            scanned.append(build_no)
            build_info = jenkins_proxy.get_build_info(arch_job_path, build_no)
            if not build_info or "actions" not in build_info:
                continue
            build_ts = build_info.get("timestamp")
            if trigger_timestamp and build_ts is not None and build_ts < trigger_timestamp:
                logger.info("build #%s of %s (ts=%s) is older than trigger start (ts=%s), "
                            "time bound reached, stop scanning",
                            build_no, arch_job_path, build_ts, trigger_timestamp)
                break
            _, cause_job, cause_build_no = JenkinsProxy.get_build_trigger_reason(build_info)
            if cause_build_no == trigger_build_no and cause_job == trigger_job_path:
                logger.info("build #%s of %s is triggered by %s #%s, scanned builds: %s",
                            build_no, arch_job_path, trigger_job_path, trigger_build_no, scanned)
                return build_info

        logger.info("no build of %s is triggered by %s #%s, scanned builds: %s",
                    arch_job_path, trigger_job_path, trigger_build_no, scanned)
        return None

    def _discover_and_complete_builds(self, jenkins_proxy):
        """
        通过 Jenkins API 主动发现所有由 trigger build 触发的下游构建任务。
        补充 ARCH_BUILD_INFO 中可能缺失的构建（如 trigger 超时导致的遗漏），
        并标记被中止或从未触发的任务为 ABORTED。
        覆盖所有下游任务：arch 构建任务（x86-64/aarch64/riscv64）及自定义检查任务（如 pre-commit）。
        """
        if not self._trigger_builds:
            logger.warning("no trigger builds, skip discovering downstream builds")
            return

        trigger_build = self._trigger_builds[0]
        if not trigger_build or "url" not in trigger_build:
            logger.warning("invalid trigger build info, skip discovering")
            return

        try:
            trigger_job_path, trigger_build_no_str = JenkinsProxy.get_job_path_build_no_from_build_url(
                trigger_build["url"])
            trigger_build_no = int(trigger_build_no_str)
        except (TypeError, ValueError) as parse_ex:
            logger.warning("invalid trigger build url %s, skip discovering downstream builds: %s",
                           trigger_build.get("url"), parse_ex)
            return
        trigger_result = trigger_build.get("result")
        trigger_timestamp = trigger_build.get("timestamp")

        if trigger_result != "ABORTED":
            logger.info("trigger build %s #%s result=%s (not ABORTED), "
                        "keep original build info, skip discovery",
                        trigger_job_path, trigger_build_no, trigger_result)
            return

        logger.info("discovering downstream builds for aborted trigger %s #%s",
                    trigger_job_path, trigger_build_no)

        trigger_job_info = jenkins_proxy.get_job_info(trigger_job_path)
        if not trigger_job_info:
            logger.warning("failed to get trigger job info for %s", trigger_job_path)
            return

        existing_urls = {b.get("url") for b in self._compile_builds if b and b.get("url")}

        for project in trigger_job_info.get("downstreamProjects", []):
            project_url = project.get("url", "")
            project_name = project.get("name", "")

            if "/comment/" in project_url:
                continue

            label = self._parse_job_label_from_url(project_url, project_name)
            job_path = JenkinsProxy.get_job_path_from_job_url(project_url)
            found_build = self._find_build_by_upstream(
                jenkins_proxy, job_path, trigger_job_path, trigger_build_no, trigger_timestamp)

            if found_build is None:
                logger.warning("job %s (label=%s) was not triggered by trigger #%s",
                               job_path, label, trigger_build_no)
                self._missing_arches.append(label)
                continue

            found_url = found_build.get("url", "")

            if found_build.get("building") or found_build.get("result") == "ABORTED":
                logger.warning("job %s build %s is still running or aborted, marking as aborted",
                               label, found_url)
                self._aborted_arches.append(label)
                if found_url in existing_urls:
                    self._compile_builds = [
                        b for b in self._compile_builds
                        if b and b.get("url") != found_url]
                    existing_urls.discard(found_url)
                continue

            if found_url in existing_urls:
                logger.info("job %s build already in _compile_builds, skip", label)
                continue

            self._compile_builds.append(found_build)
            existing_urls.add(found_url)


    def _comment_build_html_format(self):
        """
        组装构建信息，并评论pr
        :param jenkins_proxy: JenkinsProxy object
        :return:
        """
        comments = ["<table>", self.comment_html_table_th()]

        if self._trigger_builds:
            logger.debug("get trigger_builds")
            comments.extend(self._comment_of_ac(self._trigger_builds[0]))
        if self._compile_builds:
            comments.extend(self._comment_of_check_item(self._compile_builds))

        comments.extend(self._comment_of_aborted_arches())

        comments.append("</table>")
        return comments

    def _comment_of_aborted_arches(self):
        """
        Generate comment rows for aborted or not-triggered downstream jobs.
        """
        comments = []
        for arch in self._missing_arches + self._aborted_arches:
            logger.info("arch %s was aborted or not triggered, commenting as aborted", arch)
            comments.append(
                "<tr><td>{}</td> <td>{}</td> <td>{}<strong>{}</strong></td> <td></td> <td></td></tr>".format(
                    arch, "check_build", "&#10060;", "ABORTED"))
            self.check_item_result[arch] = {"check_build": "ABORTED"}
        return comments

    def _comment_of_ac(self, build):
        """
        组装门禁检查结果
        :param build: Jenkins Build object，门禁检查jenkins构建对象
        :return:
        """
        comments = []
        acl = self.get_acl()

        for index, item in enumerate(acl):
            ac_result = ACResult.get_instance(item["result"])

            # 构建 details 列内容
            detail_display = ""
            if item.get("details"):
                detail_display = "<br/>".join(["&#8226; " + html_escape(d) for d in item["details"]])

            if index == 0:
                build_url = JenkinsProxy.get_log_url_from_job_url(build["url"])
                comments.append(self.__class__.comment_html_table_tr(
                    TableRowData(
                        name=item["name"],
                        detail=detail_display,
                        icon=ac_result.emoji,
                        status=ac_result.hint,
                        href=build_url,
                        build_no=build["number"],
                        rowspan=len(acl)
                    )))
            else:
                comments.append(self.__class__.comment_html_table_tr_rowspan(
                    item["name"], detail_display, ac_result.emoji, ac_result.hint))
            self.ac_result[item["name"]] = ac_result.hint
        logger.info("ac comment: %s", comments)

        return comments

    def _comment_of_compare_package_details(self, check_result_file, tbranch):
        """
        compare package details
        :param:
        :return:
        """
        comments = []
        message = [f"如下为接口变更检查结果，目标分支为{tbranch}，请PR提交者check差异信息"]
        comments_title = ["<table> <tr><th>Arch Name</th> <th>Check Items</th> <th>Rpm Name</th> <th>Check Result</th> "
                          "<th>Build Details</th></tr>"]
        logger.info("start get comment of compare package details.")
        for result_file in check_result_file.split(","):
            logger.info("check_result_file: %s", result_file)
            if not os.path.exists(result_file):
                logger.info("%s not exists", result_file)
                continue
            for build in self._compile_builds:
                arch_cmp_result = "SUCCESS"
                name = build.get("arch") or JenkinsProxy.get_job_path_from_job_url(build["url"])
                logger.info("check build %s", name)
                arch_result, arch_name = self._match(name, result_file, build.get("arch"))
                if not arch_result:  # 找到匹配的jenkins build
                    continue
                logger.info("build \"%s\" match", name)

                status = build["result"]
                logger.info("build state: %s", status)
                content = {}
                if ACResult.get_instance(status) == SUCCESS:  # 保证build状态成功
                    with open(result_file, "r") as f:
                        try:
                            content = yaml.safe_load(f)
                        except YAMLError:  # yaml base exception
                            logger.exception("illegal yaml format of compare package comment file ")
                compare_details = content.get("compare_details", {})
                logger.info("comment: %s", compare_details)
                for index, item in enumerate(compare_details):
                    rpm_name = compare_details.get(item, [])
                    check_item = item.replace(" ", "_")
                    result = "FAILED" if rpm_name else "SUCCESS"
                    if item == "delete_rpms" and rpm_name:
                        for single_result in rpm_name:
                            if single_result.get("RPM Level") in ["level3", "level4"] and single_result.get(
                                    "Obsoletes") == "yes" and single_result.get("Provides") == "yes":
                                result = "WARNING"
                            else:
                                result = "FAILED"
                        rpm_name = [self._get_rpm_name(single.get('Name', '')) for single in rpm_name]
                    elif item == "add_rpms" and rpm_name:
                        rpm_name = [self._get_rpm_name(single.get('Name', '')) for single in rpm_name]
                    if result == "FAILED":
                        arch_cmp_result = "FAILED"
                    compare_result = ACResult.get_instance(result)
                    if index == 0:
                        comments.append("<tr><td rowspan={}>compare_package({})</td> <td>{}</td> <td>{}</td> "
                                        "<td>{}<strong>{}</strong></td> <td rowspan={}><a href={}>{}{}</a></td></tr>"
                                        .format(len(compare_details), arch_name, check_item, "<br>".join(rpm_name),
                                                compare_result.emoji, compare_result.hint, len(compare_details),
                                                self._format_build_url(build), "#", build["number"]))
                    else:
                        comments.append("<tr><td>{}</td> <td>{}</td> <td>{}<strong>{}</strong></td></tr>".format(
                            check_item, "<br>".join(rpm_name), compare_result.emoji, compare_result.hint))
                self.compare_package_result[arch_name] = arch_cmp_result
        if comments:
            comments = message + comments_title + comments
            comments.append("</table>")
        logger.info("compare package comment: %s", comments)

        return comments

    def _comment_of_compare_package_issue(self, check_result_file, all_detail_files, url, commit_id):
        """
        compare package details
        :param check_result_file:
        :param all_detail_files:
        :param url: details报告地址
        :param commit_id: pr commit id
        :return:
        """
        comments, detail_comments = [], []
        logger.info("start get comment of compare package issue.")
        for result_file in check_result_file.split(","):
            if not os.path.exists(result_file):
                logger.info("%s not exists", result_file)
                continue
            for build in self._compile_builds:
                name = build.get("arch") or JenkinsProxy.get_job_path_from_job_url(build["url"])
                # name: job path
                logger.info("check build %s", name)
                arch_result, arch_name = self._match(name, result_file, build.get("arch"))
                if not arch_result:  # 找到匹配的jenkins build
                    continue
                logger.info("build \"%s\" match", name)
                logger.info("build state: %s", build["result"])
                content = {}
                if ACResult.get_instance(build["result"]) == SUCCESS:  # 保证build状态成功
                    with open(result_file, "r") as f:
                        try:
                            content = yaml.safe_load(f)
                        except YAMLError:  # yaml base exception
                            logger.exception("illegal yaml format of compare package comment file ")
                summary_details, map_rpm_level = self._filter_focus_on_rpms(content)
                logger.info("comment: %s, rpm level: %s", summary_details, map_rpm_level)
                if not summary_details:
                    break
                for index, item in enumerate(summary_details):
                    rpm_name = summary_details.get(item, [])
                    result = "FAILED" if rpm_name else "SUCCESS"
                    if item in ["delete_rpms", "add_rpms"] and rpm_name:
                        rpm_name = [self._get_rpm_name(single.get('Name', '')) for single in rpm_name]
                    compare_result = ACResult.get_instance(result)
                    rpm_level = [map_rpm_level.get(rpm) for rpm in rpm_name]
                    if index == 0:
                        comments.append(
                            "<tr><td rowspan={}>compare_package({})</td> <td>{}</td> <td>{}</td> <td>{}</td>"
                            "<td>{}<strong>{}</strong></td> </tr>"
                                .format(len(summary_details), arch_name, item, "<br>".join(rpm_name),
                                        "<br>".join(rpm_level), compare_result.emoji, compare_result.hint))
                    else:
                        comments.append(
                            "<tr><td>{}</td> <td>{}</td> <td>{}</td> <td>{}<strong>{}</strong></td></tr>".format(
                                item, "<br>".join(rpm_name), "<br>".join(rpm_level), compare_result.emoji,
                                compare_result.hint))
                detail_result_path = None
                for df in all_detail_files:
                    if arch_name in df:
                        detail_result_path = df
                        break
                if not detail_result_path or not os.path.exists(detail_result_path):
                    logger.warning("detail result file not found for arch %s", arch_name)
                    continue
                with open(detail_result_path, "r") as df:
                    detail_content = json.load(df)
                recomponent_detail = self._get_filter_cmp_details(summary_details, detail_content)
                split_details_content = json.dumps(recomponent_detail, indent=4)
                file_content = "<br>".join(split_details_content.split("\n")[:20])
                detail_comments.append(
                    f"<tr><td>{arch_name}</td><td>{file_content}<br>"
                    f"<a href={JenkinsProxy.get_log_url_from_job_url(build['url'])}>......</a></td>"
                    f"<td><a href={url.replace('replace__arch', arch_name)}>#details-{arch_name}</a></td>")

        logger.info(f"compare package comment: \n {comments}")

        comment_results = self._combine_issue_html(comments, detail_comments, commit_id)

        return comment_results

    def _comment_of_check_item(self, builds):
        """
        check item comment
        :param builds:
        :return:
        """
        comments = []

        check_branches = None
        if os.path.exists('check_build.yaml'):
            with open('check_build.yaml', 'r') as f:
                check_branches = yaml.safe_load(f)
        tbranch = os.getenv('tbranch')
        if check_branches and tbranch not in check_branches.keys():
            return comments
        for build in builds:
            status = build["result"]
            ac_result = ACResult.get_instance(status)

            if build.get("arch"):
                # GitCode Action 场景：构建结果注入时带有显式 arch，直接使用
                arch = build["arch"]
            else:
                name, _ = JenkinsProxy.get_job_path_build_no_from_build_url(build["url"])
                if "x86-64" in name:
                    arch = "x86_64"
                elif "64k" in name and "aarch64" in name:
                    arch = "aarch64_64k"
                elif "aarch64" in name:
                    arch = "aarch64"
                elif "riscv64" in name:
                    arch = "riscv64"
                else:
                    arch = name.split("/")[-2]
            if check_branches:
                arches = check_branches.get(tbranch)
                if arches:
                    if arch in arches.keys() and not arches.get(arch):
                        continue
            json_data, yaml_data = None, None
            matched_comment_file = False
            for check_item_comment_file in self._check_item_comment_files:
                logger.info(f"check_item_comment_file:{check_item_comment_file}")
                if not os.path.exists(check_item_comment_file):
                    logger.info("%s not exists", check_item_comment_file)
                    continue
                # 统一走 _match（此处 arch 已解析：Action 场景显式注入，Jenkins 场景从 name 解析）
                matched, _ = self._match(arch, check_item_comment_file, arch)

                # Action 场景（arch 显式注入）：comment 文件与本次 run 的 artifact 同源，内容可信，
                # 只要存在且匹配即读取——build 阶段聚合 rc 会因 install/license 失败而为 FAILURE，
                # 但文件内仍含 build/install/license 明细，必须读取才能如实渲染
                # （否则 install/license 行丢失，只剩一条 check_build FAILED）。
                # Jenkins 场景：原守卫"仅构建成功时读取"覆盖的是 job FAILURE = 文件未上传 = 残留；
                # ci_guard 流程下 install/license 失败也会使整体 job FAILURE，但 comment 文件
                # 在每次检查后都会重新上传（内容准确），沿用原守卫会丢失明细、错把 install/license
                # 失败渲染成 check_build FAILED。故在 SUCCESS 之外放行"新鲜文件"（本地 mtime 不早
                # 于本次构建开始，见 _comment_file_is_fresh）；硬杀/首写前崩溃/上传失败留下的残留
                # 仍被挡住，维持原有保守渲染。
                trusted = bool(build.get("arch"))
                # 放行条件先求值到局部变量（or 保持短路），避免 if 中布尔表达式过多（G.CTL.03）
                readable = trusted or ACResult.get_instance(status) == SUCCESS \
                    or self._comment_file_is_fresh(check_item_comment_file, build)
                if matched and readable:
                    matched_comment_file = True
                    with open(check_item_comment_file, "r") as data:
                        try:
                            json_data = json.load(data)
                        except json.decoder.JSONDecodeError:
                            logger.error("%s is not an legal json file", os.path.basename(check_item_comment_file))
                            json_data = None
                            with open(check_item_comment_file, "r") as data:
                                try:
                                    yaml_data = yaml.safe_load(data)
                                except YAMLError:
                                    logger.error("%s is not an legal yaml file",
                                                 os.path.basename(check_item_comment_file))
                        else:
                            yaml_data = None
                    break
            # 64k variant 构建：构建成功但没有任何对应的检查结果文件
            # （该分支不支持 64k，64k 构建工程未跑 check_install/license，未上传 comment 文件），
            # 跳过整行评论；构建失败时仍正常评论失败结果
            if "64k" in arch and ac_result == SUCCESS and not matched_comment_file:
                logger.info("arch %s build success but no matched check item comment file, skip it", arch)
                continue
            comment = self._comment_of_combine_item(arch, build, ac_result, json_data=json_data, yaml_data=yaml_data)
            comments.extend(comment)
        return comments

    def _comment_of_combine_item(self, arch, build, ac_result, json_data=None, yaml_data=None):
        """
        check item combine comment
        :param json_data:
        :param yaml_data:
        :param arch:
        :param build:
        :return:
        """
        comments = []
        arch_dict = {}
        check_item_info = {}
        if json_data:
            logger.info(f"JSON DATA:{json_data}")
            single_build_result = self._get_dict(["single_build_check", "current_result"], json_data)
            check_install_result = self._get_dict(["single_install_check", "current_result"], json_data)
            package_license_result = self._get_dict(["package_license_check", "current_result"], json_data)
            # 段缺失的填充值取决于 build 阶段结果：
            #   build 失败 → 后续阶段被短路跳过（skipped，未执行 ≠ 检测失败）；
            #   build 成功 → 阶段本应执行，段缺失说明检查执行了但异常崩溃未写结果
            #   （如 license 调 SBOM 服务连接重置崩溃，JSON 停留在上一阶段快照）→ failed
            build_stage_failed = bool(single_build_result) and single_build_result != "success"
            filler = "skipped" if build_stage_failed else "failed"
            check_item_info["check_install"] = check_install_result if check_install_result else filler
            check_item_info["check_license"] = package_license_result if package_license_result else filler
        elif yaml_data:
            logger.info(f"YAML DATA:{yaml_data}")
            single_build_result = build["result"]
            check_item_info["check_install"] = yaml_data[0]["result"]
        else:
            single_build_result = build["result"]
        if check_item_info and check_item_info.get("check_install").lower() not in ("success", "skipped"):
            self.check_install_result = False
        # license 判定：仅显式 failed 才置 False。
        # exclude（A-guard 白名单仓豁免，license 检查必然失败的 repo）等同通过，
        # 不阻断 ci_failed / ci_block_force_merge，表格渲染为EXCLUDE。
        if check_item_info and check_item_info.get("check_license").lower() not in ("success", "skipped", "exclude"):
            self.check_license_result = False
        logger.info(f"single_build_result:{single_build_result}")
        logger.info(f"check_item_info:{check_item_info}")
        # 收集所有 per-spec support_arch 信息
        support_arch_map = {}  # {spec_name: "x86_64 aarch64 ..."}
        for f in glob.glob("support_arch_*"):
            spec_name = os.path.basename(f).replace("support_arch_", "")
            try:
                with open(f, "r") as sf:
                    support_arch_map[spec_name] = sf.readline().strip()
            except IOError:
                logger.warning("failed to read support_arch file: %s", f)

        base_arch = arch.split("_64k")[0] if "_64k" in arch else arch

        # 读取 PR 修改的 spec 清单（trigger 阶段生成）。
        # 无清单时以 support_arch_map 的 key 作为 spec 集合（兼容旧 trigger 数据）
        changed_specs = None
        if os.path.exists("spec_list"):
            with open("spec_list", "r") as sf:
                changed_specs = [s for s in sf.read().split() if s]
        if not changed_specs:
            changed_specs = list(support_arch_map.keys())

        # 受限 spec：有 support_arch 文件且当前 arch 不在支持列表。
        # 无 support_arch 文件的 spec 视为无架构限制，不列入 excluded_specs
        excluded_specs = []
        for spec in changed_specs:
            support_arch = support_arch_map.get(spec)
            if support_arch is not None and base_arch not in support_arch.split():
                excluded_specs.append(spec)

        if not excluded_specs and json_data:
            build_detail = self._get_dict(["single_build_check", "build_detail"], json_data) or []
            for d in build_detail:
                if not isinstance(d, dict) or d.get("result") != "excluded":
                    continue
                if d.get("package"):
                    excluded_specs.append(d["package"])
            if excluded_specs:
                target_pkgs = self._get_dict(["target_packages", "packages"], json_data) or []
                detail_pkgs = [d.get("package") for d in build_detail
                               if isinstance(d, dict) and d.get("package")]
                changed_specs = list(dict.fromkeys(target_pkgs + detail_pkgs))

        if changed_specs:
            if len(excluded_specs) == len(changed_specs):
                # 所有修改的 spec 都不支持当前 arch
                ac_result = ACResult.get_instance("EXCLUDE")
                item_num = 3
            else:
                # 部分或全部 spec 支持当前 arch，取正常结果
                ac_result = ACResult.get_instance(single_build_result)
                item_num = len(check_item_info) - list(check_item_info.values()).count(None) + 1
        else:
            # 兼容旧的单文件格式
            if os.path.exists("support_arch"):
                with open("support_arch", "r") as s_file:
                    support_content = s_file.readline()
                    if base_arch not in support_content.split():
                        ac_result = ACResult.get_instance("EXCLUDE")
                        item_num = 3
                    else:
                        ac_result = ACResult.get_instance(single_build_result)
                        item_num = len(check_item_info) - list(check_item_info.values()).count(None) + 1
            else:
                ac_result = ACResult.get_instance(single_build_result)
                item_num = len(check_item_info) - list(check_item_info.values()).count(None) + 1
        comments.append("<tr><td rowspan={}>{}</td> <td>{}</td> <td>{}<strong>{}</strong></td> <td></td> " \
                "<td rowspan={}><a href=\"{}\">#{}</a></td></tr>".format(
            item_num, arch, "check_build", ac_result.emoji, ac_result.hint, item_num,
            self._format_build_url(build), build["number"]))
        arch_dict["check_build"] = ac_result.hint

        if ac_result.hint == "EXCLUDE":
            comments.append("<tr><td>{}</td> <td>{}<strong>{}</strong></td> <td></td>".format(
                "check_install", ac_result.emoji, ac_result.hint))
            comments.append("<tr><td>{}</td> <td>{}<strong>{}</strong></td> <td></td>".format(
                "check_license", ac_result.emoji, ac_result.hint))
            arch_dict["check_install"] = ac_result.hint
            arch_dict["check_license"] = ac_result.hint
        else:
            for check_item, check_result in check_item_info.items():
                if check_result:
                    if check_result.lower() == "skipped":
                        # build 失败短路未执行：灰色 SKIPPED 样式（区别于实测 FAILED）；
                        # 不走 get_instance（其映射表无 skipped，会误兜底为 FAILED）
                        comments.append("<tr><td>{}</td> <td>&#9898;<strong>SKIPPED</strong></td> <td></td>"
                                        .format(check_item))
                        arch_dict[check_item] = "SKIPPED"
                        continue
                    check_result = ACResult.get_instance(check_result)
                    comments.append("<tr><td>{}</td> <td>{}<strong>{}</strong></td> <td></td>".format(
                        check_item, check_result.emoji, check_result.hint))
                    arch_dict[check_item] = check_result.hint

        # 逐 spec 追加构建结果备注行。
        # 数据由 A-guard build 阶段写入（部分成功，或存在无构建结果的 target 包时才有该字段），
        # 失败/无结果的包只在本行展示；build 失败时后续 install/license 已被流水线跳过。
        partial_build = json_data.get("build_partial_success") if json_data else None
        if partial_build:
            success_packages = partial_build.get("packages") or []
            failed_packages = partial_build.get("failed_packages") or []
            no_result_packages = partial_build.get("no_result_packages") or []
            build_result_parts = []
            if success_packages:
                build_result_parts.append(
                    "{} 构建成功".format(
                        "、".join(html_escape(p) for p in success_packages)
                    )
                )
            if failed_packages:
                build_result_parts.append(
                    "{} 构建失败".format(
                        "、".join(html_escape(p) for p in failed_packages)
                    )
                )
            if no_result_packages:
                build_result_parts.append(
                    "{} 无构建结果".format(
                        "、".join(html_escape(p) for p in no_result_packages)
                    )
                )
            if build_result_parts:
                comments.append(
                    "<tr><td colspan=5>{}<strong>各 spec 构建结果</strong>：{}</td></tr>".format(
                        "&#9888;", "；".join(build_result_parts)
                    )
                )

        # 多 spec 场景下追加 EXCLUDE 备注行
        if excluded_specs and len(excluded_specs) < len(changed_specs):
            exclude_hint = ACResult.get_instance("EXCLUDE")
            comments.append(
                "<tr><td colspan=5>{}<strong> {}</strong>：因 ExclusiveArch 不支持 {}，"
                "已跳过验证</td></tr>".format(
                    exclude_hint.emoji,
                    ", ".join(excluded_specs),
                    base_arch
                )
            )

        self.check_item_result[arch] = arch_dict
        logger.info("check item comment: %s", comments)

        return comments

    @staticmethod
    def _format_build_url(build):
        """
        构造 Build Details 链接地址。
        GitCode Action 场景：url 为完整流水线链接（含 actions/runs），直接使用，不拼接日志服务后缀；
        Jenkins 场景：url 转为日志服务器链接，减少 Jenkins 暴露面。
        """
        url = build.get("url") or ""
        if not url:
            # url 未注入（本地复现/workflow 漏配）时返回空串，避免渲染出 href="console" 死链
            return ""
        if "actions/runs" in url:
            return url
        return JenkinsProxy.get_log_url_from_job_url(url)

    @classmethod
    def comment_html_table_th(cls):
        """
        table header
        """
        return "<tr><th colspan=2>Check Name</th> <th>Build Result</th> <th>详情</th> <th>Build Details</th></tr>"

    @classmethod
    def comment_html_table_tr(cls, row_data):
        """
        one row or span row
        :param row_data: TableRowData instance
        """
        return "<tr><td colspan=2>{}</td> <td>{}<strong>{}</strong></td> <td>{}</td> " \
               "<td rowspan={}><a href={}>{}{}</a></td></tr>".format(
            row_data.name, row_data.icon, row_data.status, row_data.detail,
            row_data.rowspan, row_data.href, "#" if row_data.hashtag else "", row_data.build_no)

    @classmethod
    def comment_html_table_tr_rowspan(cls, name, detail, icon, status):
        """
        span row
        """
        return ("<tr><td colspan=2>{}</td> <td>{}<strong>{}</strong></td>"
                " <td>{}</td></tr>".format(name, icon, status, detail))

    def _get_job_url(self, comment_url):
        """
        get_job_url
        :param url:
        :return:
        """
        build_urls = {"trigger": self._trigger_builds[0]["url"],
                      "comment": os.path.join(comment_url, os.environ.get("BUILD_ID"))
                      }
        for build in self._compile_builds:
            arch = ""
            try:
                arch_index = 3
                list_step = 2
                if build["url"]:
                    job_path = re.sub(r"http[s]?://", "", build["url"])
                    arch = job_path.split("/")[::list_step][arch_index]
            except IndexError:
                logger.info("get arch from job failed, index error.")
            except KeyError:
                logger.info("not find build url key")
            if arch:
                build_urls[arch] = build["url"]

        return build_urls

    def _get_all_job_result(self, check_details):
        """
        get_all_job_result
        :return:
        """

        check_details["static_code"] = self.ac_result
        for arch, arch_result in self.check_item_result.items():
            if self.compare_package_result.get(arch):
                arch_result["compare_package"] = self.compare_package_result.get(arch)
            check_details[arch] = arch_result

        return check_details

    def get_all_result_to_kafka(self, comment_url):
        """
        名称            类型    必选  说明
        build_urls      字典    是    包含多个门禁工程链接和显示文本
        check_total     字符串  是    门禁整体结果
        check_details   字典    是    门禁各个检查项结果
        :return:
        """
        check_details = {}
        build_urls = self._get_job_url(comment_url)
        self._get_all_job_result(check_details)

        if self.check_build_result() == SUCCESS:
            check_total = 'SUCCESS'
        else:
            check_total = 'FAILED'

        all_dict = {"build_urls": build_urls,
                    "check_total": check_total,
                    "check_details": check_details
                    }
        logger.info("all_dict = %s", all_dict)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        modes = stat.S_IWUSR | stat.S_IRUSR
        try:
            with os.fdopen(os.open("build_result.yaml", flags, modes), "w") as f:
                yaml.safe_dump(all_dict, f)
        except IOError:
            logger.exception("save build result file exception")


def init_args():
    """
    init args
    :return:
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("-p", type=int, dest="pr", help="pull request number")
    parser.add_argument("-m", type=str, dest="comment_id", help="uniq comment id")
    parser.add_argument("-c", type=str, dest="committer", help="commiter")
    parser.add_argument("-o", type=str, dest="owner", help="atomgit owner")
    parser.add_argument("-r", type=str, dest="repo", help="repo name")
    parser.add_argument("-t", type=str, dest="atomgit_token", help="api token, local debug only")

    parser.add_argument("-b", type=str, dest="jenkins_base_url", default="https://ci.openeuler.openatom.cn/",
                        help="jenkins base url")
    parser.add_argument("-u", type=str, dest="jenkins_user", help="repo name")
    parser.add_argument("-j", type=str, dest="jenkins_api_token",
                        help="jenkins api token, local debug only")
    parser.add_argument("-f", type=str, dest="check_result_file", default="", help="compare package check item result")
    parser.add_argument("-d", type=str, dest="detail_result_file", default="",
                        help="compare package check detail result")
    parser.add_argument("-l", type=str, dest="detail_analyse_url", default="",
                        help="compare package detail analyse url")
    parser.add_argument("-a", type=str, dest="check_item_comment_files", nargs="*", help="check item comment files")
    parser.add_argument("-tb", type=str, dest="tbranch", help="target branch")

    parser.add_argument("--disable", dest="enable", default=True, action="store_false", help="comment to gitcode switch")
    parser.add_argument("--platform", type=str, dest="platform", default="gitcode", help="gitee/gitcode/github")

    return parser.parse_args()


if "__main__" == __name__:
    args = init_args()
    if not args.enable:
        sys.exit(0)

    _ = not os.path.exists("log") and os.mkdir("log")
    logger_conf_path = os.path.realpath(os.path.join(os.path.realpath(__file__), "../../conf/logger.conf"))
    logging.config.fileConfig(logger_conf_path)
    logger = logging.getLogger("build")

    dd = DistDataset()
    dd.set_attr_stime("comment.job.stime")

    # gitee pr tag
    gp = build_code_proxy(args.platform, args.owner, args.repo, args.atomgit_token)
    gp.delete_tag_of_pr(args.pr, "ci_processing")

    jp = build_jenkins_proxy(args.jenkins_base_url, args.jenkins_user, args.jenkins_api_token)
    job_url, build_time, reason = jp.get_job_build_info(os.environ.get("JOB_NAME"), int(os.environ.get("BUILD_ID")))
    dd.set_attr_ctime("comment.job.ctime", build_time)
    dd.set_attr("comment.job.link", job_url)
    dd.set_attr("comment.trigger.reason", reason)

    dd.set_attr_stime("comment.build.stime")

    comment = Comment(args.pr, jp, *args.check_item_comment_files) \
        if args.check_item_comment_files else Comment(args.pr, jp)
    logger.info("comment: build result......")
    comment_content = comment.comment_build(gp)
    dd.set_attr_etime("comment.build.etime")
    dd.set_attr("comment.build.content.html", comment_content)

    result_list = [comment.check_ac_result(), comment.check_install_result, comment.check_license_result]

    # ci_block_force_merge：必须通过的检查（check_lfs/check_sca/license）任一失败
    # 则打此标签禁止强制合 PR，全部通过则清理。comment job 是唯一能同时看到三项
    # 结果的汇总点——check_lfsconfig/check_sca 结果在 env ACL（AC job 注入），
    # license 在 comment_build 渲染的 check_license_result（任一架构失败即 False，
    # 数据缺失视为 failed，均沿用既有 ci_failed 判定语义）。
    must_go_failed = False
    for ac_item in comment.get_acl():
        if ac_item.get("name") in ("check_lfsconfig", "check_sca") and ac_item.get("result") == 2:
            must_go_failed = True
            break
    if not comment.check_license_result:
        must_go_failed = True
    try:
        if must_go_failed:
            gp.create_tags_of_pr(args.pr, "ci_block_force_merge")
            logger.info("must-pass 检查(check_lfs/check_sca/license)存在失败, 已设置 ci_block_force_merge")
        else:
            gp.delete_tag_of_pr(args.pr, "ci_block_force_merge")
            logger.info("must-pass 检查(check_lfs/check_sca/license)全部通过, 已清理 ci_block_force_merge")
    except Exception as ex:
        logger.warning("更新 ci_block_force_merge 标签失败: %s", ex)

    if comment.check_build_result() == SUCCESS and comment.check_install_result:
        if comment.check_ac_result() and comment.check_license_result:
            gp.delete_tag_of_pr(args.pr, "ci_failed")
            gp.create_tags_of_pr(args.pr, "ci_successful")
            dd.set_attr("comment.build.tags", ["ci_successful"])
            dd.set_attr("comment.build.result", "successful")
        else:
            gp.delete_tag_of_pr(args.pr, "ci_successful")
            gp.create_tags_of_pr(args.pr, "ci_failed")
            dd.set_attr("comment.build.tags", ["ci_failed"])
            dd.set_attr("comment.build.result", "failed")
        if args.check_result_file:
            comment.comment_compare_package_details(gp, args.check_result_file, args.tbranch)
    else:
        gp.delete_tag_of_pr(args.pr, "ci_successful")
        gp.create_tags_of_pr(args.pr, "ci_failed")
        dd.set_attr("comment.build.tags", ["ci_failed"])
        dd.set_attr("comment.build.result", "failed")
    if args.owner != "openeuler":
        comment.get_all_result_to_kafka(job_url)

    logger.info("comment: at committer......")
    comment.comment_at(args.committer, gp)

    dd.set_attr_etime("comment.job.etime")

    # suppress python warning
    warnings.filterwarnings("ignore")
    logging.getLogger("elasticsearch").setLevel(logging.WARNING)
    logging.getLogger("kafka").setLevel(logging.WARNING)

    # upload to es
    # kp = KafkaProducerProxy(brokers=os.environ["KAFKAURL"].split(","))
    query = {"term": {"id": args.comment_id}}
    script = {"lang": "painless", "source": "ctx._source.comment = params.comment", "params": dd.to_dict()}
    # kp.send("openeuler_statewall_ci_ac", key=args.comment_id, value=dd.to_dict())
