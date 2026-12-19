import discord
import os
import re
import aiohttp
import locale
import datetime
from discord.ext import commands  # Bot Commands Frameworkのインポート
from logging import getLogger
from datetime import timedelta, timezone
from .modules.savefile import SaveFile
from .modules import settings
from .modules.scrapboxsidandpnames import ScrapboxSidAndPnames

LOG = getLogger('assistantbot')

# コグとして用いるクラスを定義。
class OnMessageCog(commands.Cog, name="メッセージイベント用"):
    FILEPATH = 'modules/files/temp'
    TWITTER_URL = 'https://x.com/'
    TWITTER_OR_X_URL = 'https://(?:(?:twitter)|x)\.com/'
    TWITTER_STATUS_URL = TWITTER_OR_X_URL + '.+?/status/(\d+)'
    # syndicationが403になるためFxTwitter APIへ変更(v2を優先しつつ互換パスもフォールバック)
    FXTWITTER_API_URLS = (
        'https://api.fxtwitter.com/2/status/{}',
        'https://api.fxtwitter.com/i/status/{}',
    )
    TWIMG_URL = '(https://pbs.twimg.com/media/.+)'
    JST = timezone(timedelta(hours=9), 'JST')
    MAX_EMBEDS_PER_MESSAGE = 10

    # OnMessageCogクラスのコンストラクタ。Botを受取り、インスタンス変数として保持。
    def __init__(self, bot):
        self.bot = bot
        self.savefile = SaveFile()
        self.scrapboxSidAndPnames = ScrapboxSidAndPnames()

    # メッセージ変更時に実行されるイベントハンドラを定義
    @commands.Cog.listener()
    async def on_message_edit(self, beforeMessage: discord.Message, afterMessage: discord.Message):
        botUser = self.bot.user
        save_file_message_target = ''

        if beforeMessage.author == botUser:# 自分は無視する
            return
        if settings.SAVE_FILE_MESSAGE:
            save_file_message_target = settings.SAVE_FILE_MESSAGE

        rePattern = re.compile(save_file_message_target)

        LOG.debug(afterMessage)
        # LOG.debug(afterMessage.clean_content)
        # LOG.debug("save_target:" + save_file_message_target)
        if not rePattern.search(afterMessage.clean_content):# 対象のメッセージでない場合、処理を中断
            return
        else:
            await self.save_message_file(afterMessage)

    # embedsを確認し、画像ならチャンネルへ添付する
    async def save_message_file(self, targetMessage: discord.Message):
        files = []
        img_url = ''

        if len(targetMessage.embeds)  == 0:
            return

        embeds = []
        before_embeds_url = ''
        for embed in targetMessage.embeds:
            current_path = os.path.dirname(os.path.abspath(__file__))
            saved_path = ''.join([current_path, os.sep, self.FILEPATH.replace('/', os.sep)])

            if embed.image.url:
                img_url = embed.image.url

            dicted_data = embed.to_dict()
            if 'thumbnail' in dicted_data and 'url' in dicted_data['thumbnail']:
                img_url = dicted_data['thumbnail']['url']

            # LOG.debug(embed.image)
            # LOG.debug('filepath:' + saved_path)
            LOG.info(dicted_data)
            if img_url is not None and before_embeds_url != img_url:
                path = await self.savefile.download_file_to_dir(img_url, saved_path)
                before_embeds_url = img_url.replace(':large','')
                if path is not None:
                    embed_data = discord.Embed(url='https://discord.com')
                    embed_data.set_image(url=f'attachment://{path}')
                    embeds.append(embed_data)
                    full_path = saved_path + os.sep + path
                    files.append(discord.File(full_path, filename=path))
                    LOG.debug('save file: ' + full_path)
            else:
                LOG.debug('url is empty.')
                continue

        # チャンネルにファイルを添付する
        if (len(files) > 0):
            await targetMessage.reply(
                'file upload',
                files=files,
                embeds=embeds,
                mention_author=False,
                silent=True)
        else:
            return

    # メッセージ送信時に実行されるイベントハンドラを定義
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        botUser = self.bot.user

        if message.author == botUser:# 自分は無視する
            return

        # Twitter展開機能(デフォルト:TRUE)
        if settings.USE_TWITTER_EXPANDED:
            # Twitter展開(対象あり)
            twitter_url = self.extract_twitter_url(message)
            if type(twitter_url) is str and len(twitter_url) > 10:
                await self.twitter_url_expand(message, twitter_url)

        if self.scrapboxSidAndPnames.SCRAPBOX_URL_PATTERN in message.clean_content and self.scrapboxSidAndPnames.setup(message.guild):
            await self.scrapbox_url_expand(message)
        else:
            return

    # ScrapboxのURLを展開
    async def scrapbox_url_expand(self, targetMessage: discord.Message):
        if (self.scrapboxSidAndPnames.check(targetMessage)):
            embed = await self.scrapboxSidAndPnames.expand(targetMessage)
            if embed is not None:
                await targetMessage.reply(embed=embed, mention_author=False, silent=True)
        else:
            return

    # TwitterのURLを取り出す
    def extract_twitter_url(self, targetMessage: discord.Message):
        reSearch = re.compile(self.TWITTER_STATUS_URL).search(targetMessage.clean_content)
        if reSearch is not None and len(reSearch.groups()) > 0:
            if type(reSearch.group(1)) is str:
                return reSearch.group(1)

    # FxTwitterからツイートJSONを取得する(取れなければNone)
    async def _fetch_fxtwitter(self, session: aiohttp.ClientSession, twitter_status_id: str):
        headers = {'User-Agent': 'assistantbot/1.0'}
        for template in self.FXTWITTER_API_URLS:
            url = template.format(twitter_status_id)
            async with session.get(url, headers=headers) as r:
                LOG.debug(url)
                LOG.debug(r.status)
                if r.status == 200:
                    payload = await r.json()
                    LOG.info(payload)
                    tweet = payload.get('tweet') or payload.get('status')
                    if isinstance(tweet, dict):
                        return tweet
                elif r.status == 404:
                    return None
        return None

    # FxTwitterのmedia欄からDL対象と動画URLをまとめる
    def _extract_media_items(self, tweet: dict):
        media_obj = tweet.get('media') or {}
        items = media_obj.get('all') or media_obj.get('photos') or []
        dl_targets = []
        video_url = None

        for media in items:
            if not isinstance(media, dict):
                continue
            m_type = media.get('type')
            m_url = media.get('url')
            if m_type in ('video', 'gif') and not video_url:
                # 動画/GIFはurl優先、なければvariantsからmp4を拾う
                video_url = m_url
                if not video_url:
                    variants = (media.get('video_info') or {}).get('variants') or []
                    mp4s = [v for v in variants if isinstance(v, dict) and v.get('content_type') == 'video/mp4' and v.get('url')]
                    if mp4s:
                        mp4s.sort(key=lambda v: v.get('bitrate', 0), reverse=True)
                        video_url = mp4s[0].get('url')
                dl_url = media.get('thumbnail_url') or m_url
            else:
                dl_url = m_url

            if dl_url:
                dl_targets.append(dl_url)

        return dl_targets, video_url

    # 画像とEmbedを10件単位で分割して返信送信する(1通目は本文あり、2通目以降は直前返信へ画像付与)
    async def _reply_chunked_media(
        self,
        reply_target: discord.Message,
        first_body_text: str,
        cont_body_text: str,
        main_embed: discord.Embed,
        target_url: str,
        media_entries: list[tuple[str, str]],
        chunk_size: int = MAX_EMBEDS_PER_MESSAGE,
    ) -> discord.Message | None:
        if not media_entries:
            return await reply_target.reply(
                first_body_text,
                embeds=[main_embed],
                mention_author=False,
                silent=True,
            )

        last_reply: discord.Message | None = None
        total_chunks = (len(media_entries) + chunk_size - 1) // chunk_size

        for idx in range(total_chunks):
            chunk = media_entries[idx * chunk_size:(idx + 1) * chunk_size]
            chunk_files = [discord.File(full_path, filename=filename) for full_path, filename in chunk]

            if idx == 0:
                chunk_embeds = [main_embed]
                for _, filename in chunk[1:]:
                    embed_data = discord.Embed(url=target_url)
                    embed_data.set_image(url=f'attachment://{filename}')
                    chunk_embeds.append(embed_data)
                last_reply = await reply_target.reply(
                    first_body_text,
                    files=chunk_files,
                    embeds=chunk_embeds,
                    mention_author=False,
                    silent=True,
                )
            else:
                chunk_embeds = []
                for _, filename in chunk:
                    embed_data = discord.Embed(url=target_url)
                    embed_data.set_image(url=f'attachment://{filename}')
                    chunk_embeds.append(embed_data)
                parent = last_reply if last_reply is not None else reply_target
                last_reply = await parent.reply(
                    f'{cont_body_text} ({idx + 1}/{total_chunks})',
                    files=chunk_files,
                    embeds=chunk_embeds,
                    mention_author=False,
                    silent=True,
                )

        return last_reply

    # TwitterのURLを展開(FxTwitter版)
    async def twitter_url_expand(self, targetMessage: discord.Message, twitter_status_id: str):
        async with aiohttp.ClientSession() as session:
            tweet = await self._fetch_fxtwitter(session, twitter_status_id)
            if tweet is None:
                # 墓場行き(削除/非公開/404)は画像だけ助ける
                LOG.info('This URL is TweetTombstone or not found.')
                await self.save_twimg_file(targetMessage, 'TweetTombstone')
                return

            # 画像の保存
            media_entries: list[tuple[str, str]] = []
            thumbnail_url = None

            text = tweet.get('text') or ''
            dl_targets, video_url = self._extract_media_items(tweet)
            current_path = os.path.dirname(os.path.abspath(__file__))
            saved_path = ''.join([current_path, os.sep, self.FILEPATH.replace('/', os.sep)])

            for dl_url in dl_targets:
                thumbnail_url = dl_url
                path = await self.savefile.download_file_to_dir(dl_url, saved_path)
                if path is not None:
                    full_path = saved_path + os.sep + path
                    media_entries.append((full_path, path))

            author = tweet.get('author') or {}
            screen_name = author.get('screen_name') or 'i'
            author_name = author.get('name') or screen_name
            author_id = author.get('id') or ''
            title_text = f'''{author_name}(id:{author_id}) by Twitter'''

            # 末尾に残る自前ステータスURLは軽く削る(引用ありなら追記)
            text = re.sub(rf'https?://(?:x|twitter)\.com/\S+/status/{re.escape(twitter_status_id)}(?:\?\S*)?', '', text).strip()
            if tweet.get('quote'):
                text += '(引用リツイートあり)'
            description_text = text
            target_url = f'''{self.TWITTER_URL}{screen_name}/status/{twitter_status_id}'''
            twitter_profile_url = self.TWITTER_URL + screen_name

            # debug
            debug_list = [screen_name, title_text, description_text, target_url, twitter_profile_url]
            for item in debug_list:
                LOG.info(item)

            embed = discord.Embed(
                title=title_text
                , color=0x1da1f2
                , description=description_text
                , url=target_url
                )
            embed.set_author(
                name=screen_name
                , url=twitter_profile_url
                , icon_url=author.get('avatar_url')
                )
            if thumbnail_url is not None and len(media_entries) > 0:
                embed.set_thumbnail(url=thumbnail_url)
                embed.set_image(url=f'''attachment://{media_entries[0][1]}''')
            created_at = tweet.get('created_at')
            if created_at:
                try:
                    created_text = self.iso8601_to_jst_text(created_at)
                except Exception:
                    created_text = str(created_at)
                embed.add_field(name='投稿日付', value=created_text)
            embed.add_field(name='お気に入り数', value=tweet.get('likes', 0))
            embed.set_footer(
                text='From Twitter'
                , icon_url='https://i.imgur.com/NRad4mF.png')

            # 10件単位で分割送信(文章は最初の1通目のみ、2通目以降は直前返信へ画像付与)
            twi = await self._reply_chunked_media(
                reply_target=targetMessage,
                first_body_text='Twitter Expanded',
                cont_body_text='Twitter Expanded (続き)',
                main_embed=embed,
                target_url=target_url,
                media_entries=media_entries,
            )

            # 動画あり(別途返信)
            if video_url:
                await targetMessage.reply(
                    video_url,
                    mention_author=False,
                    silent=True)

            # 対応後、引用側の処理(やる気が出ないので適当)
            quote = tweet.get('quote')
            if twi and isinstance(quote, dict):
                # 画像の保存
                q_media_entries: list[tuple[str, str]] = []
                thumbnail_url = None

                q_targets, _ = self._extract_media_items(quote)
                for dl_url in q_targets:
                    thumbnail_url = dl_url
                    path = await self.savefile.download_file_to_dir(dl_url, saved_path)
                    if path is not None:
                        full_path = saved_path + os.sep + path
                        q_media_entries.append((full_path, path))

                q_author = quote.get('author') or {}
                q_screen_name = q_author.get('screen_name') or 'i'
                q_name = q_author.get('name') or q_screen_name
                q_id = q_author.get('id') or ''
                q_status_id = quote.get('id') or ''
                title_text = f'''{q_name}(id:{q_id}) by Twitter(Quoted)'''
                text = str(quote.get('text') or '')
                description_text = text
                target_url = f'''{self.TWITTER_URL}{q_screen_name}/status/{q_status_id}'''
                twitter_profile_url = self.TWITTER_URL + q_screen_name
                embed = discord.Embed(
                    title=title_text
                    , color=0x1da1f2
                    , description=description_text
                    , url=target_url
                    )
                embed.set_author(
                    name=q_screen_name
                    , url=twitter_profile_url
                    , icon_url=q_author.get('avatar_url')
                    )
                if thumbnail_url is not None and len(q_media_entries) > 0:
                    embed.set_thumbnail(url=thumbnail_url)
                    embed.set_image(url=f'''attachment://{q_media_entries[0][1]}''')
                q_created = quote.get('created_at')
                if q_created:
                    try:
                        q_created_text = self.iso8601_to_jst_text(q_created)
                    except Exception:
                        q_created_text = str(q_created)
                    embed.add_field(name='投稿日付', value=q_created_text)
                embed.add_field(name='お気に入り数', value=quote.get('likes', 0))
                embed.add_field(name='リツイート数', value=quote.get('retweets', 0))
                embed.set_footer(
                    text='From Twitter'
                    , icon_url='https://i.imgur.com/NRad4mF.png')

                await self._reply_chunked_media(
                    reply_target=twi,
                    first_body_text='Twitter Expanded2',
                    cont_body_text='Twitter Expanded2 (続き)',
                    main_embed=embed,
                    target_url=target_url,
                    media_entries=q_media_entries,
                )

    # twimgなURLを確認し、画像ならチャンネルへ添付する(10件ずつ分割して返信)
    async def save_twimg_file(self, targetMessage: discord.Message, text: str=''):
        files = []

        twimg_list = re.compile(self.TWIMG_URL).findall(targetMessage.clean_content)
        if len(twimg_list) == 0:
            return

        LOG.info(twimg_list)
        seen_urls = set()
        for raw_url in twimg_list:
            current_path = os.path.dirname(os.path.abspath(__file__))
            saved_path = ''.join([current_path, os.sep, self.FILEPATH.replace('/', os.sep)])

            img_url = raw_url.replace(':large','').replace('>','')
            LOG.debug(img_url)
            LOG.debug('filepath:' + saved_path)
            if img_url and img_url not in seen_urls:
                seen_urls.add(img_url)
                path = await self.savefile.download_file_to_dir(img_url, saved_path)
                if path is not None:
                    full_path = saved_path + os.sep + path
                    files.append(discord.File(full_path, filename=path, spoiler=True))
                    LOG.info('save file: ' + full_path)
            else:
                LOG.info('url is empty or duplicate.')
                continue

        # チャンネルにファイルを添付する(1通目は本文あり、2通目以降は直前の返信へ続きを付与)
        if len(files) > 0:
            base_message = text + ': file upload' if text is not None else 'file upload'
            chunk_size = self.MAX_EMBEDS_PER_MESSAGE
            total_chunks = (len(files) + chunk_size - 1) // chunk_size
            last_reply = None

            for idx in range(total_chunks):
                chunk_files = files[idx * chunk_size:(idx + 1) * chunk_size]
                if idx == 0:
                    first_text = base_message if total_chunks == 1 else f'{base_message} (1/{total_chunks})'
                    last_reply = await targetMessage.reply(
                        first_text,
                        files=chunk_files,
                        mention_author=False,
                        silent=True)
                else:
                    parent = last_reply if last_reply is not None else targetMessage
                    last_reply = await parent.reply(
                        f'{base_message} ({idx + 1}/{total_chunks})',
                        files=chunk_files,
                        mention_author=False,
                        silent=True)
        else:
            return

    def iso8601_to_jst_text(self, iso8601:str):
        dt_utc = datetime.datetime.fromisoformat(iso8601.replace('Z', '+00:00')) # python3.11から不要だが...
        locale.setlocale(locale.LC_TIME, 'ja_JP.UTF-8')
        return dt_utc.astimezone(self.JST).strftime('%Y/%m/%d(%a) %H:%M:%S')

async def setup(bot):
    await bot.add_cog(OnMessageCog(bot)) # OnMessageCogにBotを渡してインスタンス化し、Botにコグとして登録する
