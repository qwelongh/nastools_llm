import datetime
import re
import xml.dom.minidom
from abc import ABCMeta, abstractmethod

import log
from app.filter import Filter
from app.helper import ProgressHelper
from app.media import Media
from app.media.meta import MetaInfo
from app.utils import DomUtils, RequestUtils, StringUtils, ExceptionUtils
from app.utils.types import MediaType, SearchType
from config import Config
import random

class _IIndexClient(metaclass=ABCMeta):
    media = None
    index_type = None
    api_key = None
    host = None
    filter = None
    progress = None
    _reverse_title_sites = ['keepfriends']

    def __init__(self):
        self.media = Media()
        self.filter = Filter()
        self.progress = ProgressHelper()

    @abstractmethod
    def match(self, ctype):
        """
        匹配实例
        """
        pass

    @abstractmethod
    def get_status(self):
        """
        检查连通性
        """
        pass

    @abstractmethod
    def get_indexers(self):
        """
        :return:  indexer 信息 [(indexerId, indexerName, url)]
        """
        pass

    @abstractmethod
    def search(self, order_seq,
               indexer,
               key_word,
               filter_args: dict,
               match_media,
               in_from: SearchType):
        """
        根据关键字多线程检索
        """
        if not indexer or not key_word:
            return None
        if filter_args is None:
            filter_args = {}
        # 不在设定搜索范围的站点过滤掉
        if filter_args.get("site") and indexer.name not in filter_args.get("site"):
            return []
        # 计算耗时
        start_time = datetime.datetime.now()
        log.info(f"【{self.index_type}】开始检索Indexer：{indexer.name} ...")
        # 特殊符号处理
        search_word = StringUtils.handler_special_chars(text=key_word,
                                                        replace_word=" ",
                                                        allow_space=True)
        api_url = f"{indexer.domain}?apikey={self.api_key}&t=search&q={search_word}"
        result_array = self.__parse_torznabxml(api_url)
        if len(result_array) == 0:
            log.warn(f"【{self.index_type}】{indexer.name} 未检索到数据")
            self.progress.update(ptype='search', text=f"{indexer.name} 未检索到数据")
            return []
        else:
            log.warn(f"【{self.index_type}】{indexer.name} 返回数据：{len(result_array)}")
            return self.filter_search_results(result_array=result_array,
                                              order_seq=order_seq,
                                              indexer=indexer,
                                              filter_args=filter_args,
                                              match_media=match_media,
                                              start_time=start_time)

    @staticmethod
    def __parse_torznabxml(url):
        """
        从torznab xml中解析种子信息
        :param url: URL地址
        :return: 解析出来的种子信息列表
        """
        if not url:
            return []
        try:
            ret = RequestUtils(timeout=10).get_res(url)
        except Exception as e2:
            ExceptionUtils.exception_traceback(e2)
            return []
        if not ret:
            return []
        xmls = ret.text
        if not xmls:
            return []

        torrents = []
        try:
            # 解析XML
            dom_tree = xml.dom.minidom.parseString(xmls)
            root_node = dom_tree.documentElement
            items = root_node.getElementsByTagName("item")
            for item in items:
                try:
                    # indexer id
                    indexer_id = DomUtils.tag_value(item, "jackettindexer", "id",
                                                    default=DomUtils.tag_value(item, "prowlarrindexer", "id", ""))
                    # indexer
                    indexer = DomUtils.tag_value(item, "jackettindexer",
                                                 default=DomUtils.tag_value(item, "prowlarrindexer", default=""))

                    # 标题
                    title = DomUtils.tag_value(item, "title", default="")
                    if not title:
                        continue
                    # 种子链接
                    enclosure = DomUtils.tag_value(item, "enclosure", "url", default="")
                    if not enclosure:
                        continue
                    # 描述
                    description = DomUtils.tag_value(item, "description", default="")
                    # 种子大小
                    size = DomUtils.tag_value(item, "size", default=0)
                    # 种子页面
                    page_url = DomUtils.tag_value(item, "comments", default="")

                    # 做种数
                    seeders = 0
                    # 下载数
                    peers = 0
                    # 是否免费
                    freeleech = False
                    # 下载因子
                    downloadvolumefactor = 1.0
                    # 上传因子
                    uploadvolumefactor = 1.0
                    # imdbid
                    imdbid = ""

                    torznab_attrs = item.getElementsByTagName("torznab:attr")
                    for torznab_attr in torznab_attrs:
                        name = torznab_attr.getAttribute('name')
                        value = torznab_attr.getAttribute('value')
                        if name == "seeders":
                            seeders = value
                        if name == "peers":
                            peers = value
                        if name == "downloadvolumefactor":
                            downloadvolumefactor = value
                            if float(downloadvolumefactor) == 0:
                                freeleech = True
                        if name == "uploadvolumefactor":
                            uploadvolumefactor = value
                        if name == "imdbid":
                            imdbid = value

                    tmp_dict = {'indexer_id': indexer_id,
                                'indexer': indexer,
                                'title': title,
                                'enclosure': enclosure,
                                'description': description,
                                'size': size,
                                'seeders': seeders,
                                'peers': peers,
                                'freeleech': freeleech,
                                'downloadvolumefactor': downloadvolumefactor,
                                'uploadvolumefactor': uploadvolumefactor,
                                'page_url': page_url,
                                'imdbid': imdbid}
                    torrents.append(tmp_dict)
                except Exception as e:
                    ExceptionUtils.exception_traceback(e)
                    continue
        except Exception as e2:
            ExceptionUtils.exception_traceback(e2)
            pass

        return torrents

    def filter_search_results(self, result_array: list,
                              order_seq,
                              indexer,
                              filter_args: dict,
                              match_media,
                              start_time):
        """
        从检索结果中匹配符合资源条件的记录
        """
        ret_array = []
        index_sucess = 0
        index_rule_fail = 0
        index_match_fail = 0
        index_error = 0
        # ============ 循环外准备 ============
        all_names = set()
        team_pattern = None
        title_pattern = None
        episode_pattern = None 

        is_tv_subscribe = (
            match_media
            and match_media.tmdb_id
            and match_media.type != MediaType.MOVIE
        )
        if is_tv_subscribe:
            log.debug(f"【{self.index_type}】{indexer.name} 共检索到 {len(result_array)} 条数据，开始过滤匹配... "
                      f"tmdb_id={match_media.tmdb_id} type={match_media.type} args={filter_args}")
        if match_media and match_media.tmdb_id and match_media.type != MediaType.MOVIE:
            # 全部标题别名（已归一化）
            all_names = self.__collect_all_names(match_media)
            if all_names:
                escaped = [re.escape(n) for n in all_names if n]
                if escaped:
                    title_pattern = re.compile("|".join(escaped), re.IGNORECASE)

        # 字幕组
        if filter_args.get("team"):
            try:
                team_pattern = re.compile(
                    r"(?<=[-@\[￡【])(?:%s)(?=[@.\s\]\[】])" % filter_args["team"],
                    re.I)
            except re.error as e:
                log.warn(f"【{self.index_type}】字幕组正则编译失败：{e}")
                team_pattern = None

        # 缺失集
        need_eps = set()
        no_exists_dict = filter_args.get("no_exists") or {}
        if match_media and match_media.tmdb_id:
            tmdb_entry = no_exists_dict.get(match_media.tmdb_id) or []
            for season_info in tmdb_entry:
                for e in season_info.get("episodes") or []:
                    try:
                        need_eps.add(int(e))
                    except (ValueError, TypeError):
                        continue

        if need_eps:
            parts = []
            for e in sorted(need_eps):
                if e < 10:
                    parts.append(r"0?%d" % e)
                else:
                    parts.append(str(e))
            try:
                episode_pattern = re.compile(
                    r"(?:[Ee][Pp]?|第|\[|\s|\.)"
                    r"(?:%s)"
                    r"(?:[集话話]|\]|\s|v\d|$)"
                    % "|".join(parts),
                    re.IGNORECASE)
            except re.error as e:
                log.warn(f"【{self.index_type}】集号正则编译失败：{e}")
                episode_pattern = None
        # ==================================
        log.debug(f"【{self.index_type}】{indexer.name} 预筛正则："
                  f"title={title_pattern.pattern if title_pattern else None} "
                  f"team={team_pattern.pattern if team_pattern else None} "
                  f"episode={episode_pattern.pattern if episode_pattern else None}")
        # ==================================
        # ============ 第一遍：正则预筛 ============
        filter_arr = []
        if is_tv_subscribe and (team_pattern or title_pattern or episode_pattern):
            for item in result_array:
                if indexer.id in self._reverse_title_sites:
                    torrent_name = item.get('description')
                else:
                    torrent_name = item.get('title')

                if not torrent_name:
                    index_error += 1
                    continue

                # 字幕组
                if team_pattern is not None and not team_pattern.search(torrent_name):
                    index_rule_fail += 1
                    continue

                # 集号
                if episode_pattern is not None and not episode_pattern.search(torrent_name):
                    index_rule_fail += 1
                    continue

                # 标题（别名与种子名均归一化后匹配，忽略大小写/空格/特殊字符）
                if title_pattern is not None and not title_pattern.search(self.__normalize_name(torrent_name)):
                    index_rule_fail += 1
                    continue

                filter_arr.append(item)
        else:
            # 非订阅场景，或用不到预筛
            filter_arr = list(result_array)
        log.debug(f"【{self.index_type}】{indexer.name} 预筛后剩余 {len(filter_arr)} 条")
        # ============ 预筛后数量保护 ============
        if is_tv_subscribe and len(filter_arr) > 10:
            if (Config().get_config("llm") or {}).get("enable"):
                log.warn(
                    f"【{self.index_type}】{indexer.name} "
                    f"过滤后结果过多：{len(filter_arr)}，随机挑取3个进行LLM识别，避免误杀"
                )
                filter_arr = random.sample(filter_arr, 3)

        # 遍历结果
        for item in filter_arr:
            # 这此站标题和副标题相反
            if indexer.id in self._reverse_title_sites:
                torrent_name = item.get('description')
                description = item.get('title')
            else:
                torrent_name = item.get('title')
                description = item.get('description')
            if not torrent_name:
                index_error += 1
                continue
            enclosure = item.get('enclosure')
            size = item.get('size')
            seeders = item.get('seeders')
            peers = item.get('peers')
            page_url = item.get('page_url')
            uploadvolumefactor = round(float(item.get('uploadvolumefactor')), 1) if item.get(
                'uploadvolumefactor') is not None else 1.0
            downloadvolumefactor = round(float(item.get('downloadvolumefactor')), 1) if item.get(
                'downloadvolumefactor') is not None else 1.0
            imdbid = item.get("imdbid")
            # 全匹配模式下，非公开站点，过滤掉做种数为0的
            if filter_args.get("seeders") and not indexer.public and str(seeders) == "0":
                log.info(f"【{self.index_type}】{torrent_name} 做种数为0")
                index_rule_fail += 1
                continue

            # 识别种子名称
            meta_info = MetaInfo(title=torrent_name, subtitle=description)
            if not meta_info.get_name():
                log.info(f"【{self.index_type}】{torrent_name} 无法识别到名称")
                index_match_fail += 1
                continue
            # 大小及促销等
            meta_info.set_torrent_info(size=size,
                                       imdbid=imdbid,
                                       upload_volume_factor=uploadvolumefactor,
                                       download_volume_factor=downloadvolumefactor)

            # 先过滤掉可以明确的类型
            if meta_info.type == MediaType.TV and filter_args.get("type") == MediaType.MOVIE:
                log.info(
                    f"【{self.index_type}】{torrent_name} 是 {meta_info.type.value}，不匹配类型：{filter_args.get('type').value}")
                index_rule_fail += 1
                continue
            # 检查订阅过滤规则匹配
            match_flag, res_order, match_msg = self.filter.check_torrent_filter(meta_info=meta_info,
                                                                                filter_args=filter_args,
                                                                                uploadvolumefactor=uploadvolumefactor,
                                                                                downloadvolumefactor=downloadvolumefactor)
            if not match_flag:
                log.info(f"【{self.index_type}】{match_msg}")
                index_rule_fail += 1
                continue
            # 识别媒体信息
            if not match_media:
                # 不过滤
                media_info = meta_info
            else:
                # 0-识别并模糊匹配；1-识别并精确匹配
                if meta_info.imdb_id \
                        and match_media.imdb_id \
                        and str(meta_info.imdb_id) == str(match_media.imdb_id):
                    # IMDBID匹配，合并媒体数据
                    media_info = self.media.merge_media_info(meta_info, match_media)
                else:
                    # 查询缓存
                    cache_info = self.media.get_cache_info(meta_info)
                    if match_media \
                            and str(cache_info.get("id")) == str(match_media.tmdb_id):
                        # 缓存匹配，合并媒体数据
                        media_info = self.media.merge_media_info(meta_info, match_media)
                    else:
                        # 重新识别
                        media_info = self.media.get_media_info(title=torrent_name, subtitle=description, chinese=False)
                        if not media_info:
                            log.warn(f"【{self.index_type}】{torrent_name} 识别媒体信息出错！")
                            index_error += 1
                            continue
                        elif not media_info.tmdb_info:
                            log.info(
                                f"【{self.index_type}】{torrent_name} 识别为 {media_info.get_name()} 未匹配到媒体信息")
                            index_match_fail += 1
                            continue
                        # TMDBID是否匹配
                        if str(media_info.tmdb_id) != str(match_media.tmdb_id):
                            log.info(
                                f"【{self.index_type}】{torrent_name} 识别为 {media_info.type.value} {media_info.get_title_string()} 不匹配")
                            index_match_fail += 1
                            continue
                        # 合并媒体数据
                        media_info = self.media.merge_media_info(media_info, match_media)
                # 过滤类型
                if filter_args.get("type"):
                    if (filter_args.get("type") == MediaType.TV and media_info.type == MediaType.MOVIE) \
                            or (filter_args.get("type") == MediaType.MOVIE and media_info.type == MediaType.TV):
                        log.info(
                            f"【{self.index_type}】{torrent_name} 是 {media_info.type.value}，不是 {filter_args.get('type').value}")
                        index_rule_fail += 1
                        continue
                # 洗版
                if match_media.over_edition:
                    # 季集不完整的资源不要
                    if media_info.type != MediaType.MOVIE \
                            and media_info.get_episode_list():
                        log.info(f"【{self.index_type}】{media_info.get_title_string()}{media_info.get_season_string()} "
                                 f"正在洗版，过滤掉季集不完整的资源：{torrent_name} {description}")
                        continue
                    # 检查优先级是否更好
                    if match_media.res_order \
                            and int(res_order) <= int(match_media.res_order):
                        log.info(
                            f"【{self.index_type}】{media_info.get_title_string()}{media_info.get_season_string()} "
                            f"正在洗版，已洗版优先级：{100 - int(match_media.res_order)}，"
                            f"当前资源优先级：{100 - int(res_order)}，"
                            f"跳过低优先级或同优先级资源：{torrent_name}"
                        )
                        continue
            # 检查标题是否匹配季、集、年
            if not self.filter.is_torrent_match_sey(media_info,
                                                    filter_args.get("season"),
                                                    filter_args.get("episode"),
                                                    filter_args.get("year")):
                log.info(
                    f"【{self.index_type}】{torrent_name} 识别为 {media_info.type.value} {media_info.get_title_string()} {media_info.get_season_episode_string()} 不匹配季/集/年份")
                index_match_fail += 1
                continue

            # 匹配到了
            log.info(
                f"【{self.index_type}】{torrent_name} {description} 识别为 {media_info.get_title_string()} {media_info.get_season_episode_string()} 匹配成功")
            media_info.set_torrent_info(site=indexer.name,
                                        site_order=order_seq,
                                        enclosure=enclosure,
                                        res_order=res_order,
                                        filter_rule=filter_args.get("rule"),
                                        size=size,
                                        seeders=seeders,
                                        peers=peers,
                                        description=description,
                                        page_url=page_url,
                                        upload_volume_factor=uploadvolumefactor,
                                        download_volume_factor=downloadvolumefactor)
            if media_info not in ret_array:
                index_sucess += 1
                ret_array.append(media_info)
            else:
                index_rule_fail += 1
        # 循环结束
        # 计算耗时
        end_time = datetime.datetime.now()
        log.info(
            f"【{self.index_type}】{indexer.name} 共检索到 {len(result_array)} 条数据，过滤 {index_rule_fail}，不匹配 {index_match_fail}，错误 {index_error}，有效 {index_sucess}，耗时 {(end_time - start_time).seconds} 秒")
        self.progress.update(ptype='search',
                             text=f"{indexer.name} 共检索到 {len(result_array)} 条数据，过滤 {index_rule_fail}，不匹配 {index_match_fail}，错误 {index_error}，有效 {index_sucess}，耗时 {(end_time - start_time).seconds} 秒")
        return ret_array


    # ============ 订阅标题别名（用于检索结果预筛） ============
    # 别名缓存：key=(tmdb_id, TARGET_LANGUAGES)，value=原始别名集合，进程内共享
    _ALT_NAMES_CACHE = {}
    # 从 alternative_titles 中提取别名的国家/地区代码
    TARGET_LANGUAGES = ("CN", "JP", "US")

    @staticmethod
    def __normalize_name(name):
        """
        归一化标题：忽略大小写、空格与常见特殊字符，用于宽松匹配
        """
        if not name:
            return ""
        return StringUtils.handler_special_chars(str(name), allow_space=False).lower()

    def __get_alt_names(self, tmdb_id):
        """
        获取 alternative_titles 中 CN/JP/US 的别名（带缓存，避免重复请求 TMDB）
        """
        if not tmdb_id:
            return set()

        # 缓存的 key 必须可哈希，这里固定使用 TARGET_LANGUAGES 元组
        cache_key = (tmdb_id, self.TARGET_LANGUAGES)
        if cache_key in self._ALT_NAMES_CACHE:
            return self._ALT_NAMES_CACHE[cache_key]

        names = set()
        # 未配置 TMDB 时不请求，直接缓存空结果
        if not self.media or not self.media.tv:
            self._ALT_NAMES_CACHE[cache_key] = names
            return names

        try:
            alt_info = self.media.tv.alternative_titles(tmdb_id)
            alt_dict = dict(alt_info) if alt_info else {}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            self._ALT_NAMES_CACHE[cache_key] = names
            return names

        for item in alt_dict.get("results", []):
            if item.get("iso_3166_1") in self.TARGET_LANGUAGES:
                title = item.get("title")
                if title:
                    names.add(title)

        self._ALT_NAMES_CACHE[cache_key] = names
        return names

    def __collect_all_names(self, match_media):
        """
        收集订阅的全部别名（主标题、原名、中英文名、CN/JP/US 别名），归一化后返回集合
        """
        names = set()

        # 主标题 + 原名
        if match_media.tmdb_info:
            for key in ["title", "name", "original_title", "original_name"]:
                v = match_media.tmdb_info.get(key)
                if v:
                    names.add(v)
        # MetaInfo 自带
        for attr in ["cn_name", "en_name"]:
            v = getattr(match_media, attr, None)
            if v:
                names.add(v)

        # alternative_titles CN/JP/US
        names.update(self.__get_alt_names(match_media.tmdb_id))

        # 归一化后返回，供正则预筛使用
        return {self.__normalize_name(n) for n in names if n}
