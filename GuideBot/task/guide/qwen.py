"""Qwen visitor answers with the same M260C and prepared-tour controller."""
import asyncio
from contextlib import asynccontextmanager

from GuideBot.conversation.providers.qwen.session import QwenM260CSession
from GuideBot.task.guide.doubao import TourQuestionSession
from GuideBot.task.guide.qwen_preconnection import QwenPreconnection


class QwenTourSession(TourQuestionSession, QwenM260CSession):
    """Keep wake/Enter interruption, resume cues, playback and actions local."""

    background_qwen = True

    def _make_wait_prompt(self):
        from GuideBot.conversation.providers.qwen.wait_prompt import ConsultantWaitPrompt
        return ConsultantWaitPrompt(self.speaker, self.report)

    async def _dialogue(self):
        if not self.background_qwen:
            return await super()._dialogue()
        self.preconnection = QwenPreconnection(super()._connected_dialog, self.report)
        try:
            await super()._dialogue()
        finally:
            await self.preconnection.close()

    @asynccontextmanager
    async def _connected_dialog(self):
        yield self.preconnection

    async def _wake_tour(self, ws, state, rid, source):
        if self.background_qwen and state == 'wake':
            ws.reserve()
        await super()._wake_tour(ws, state, rid, source)

    async def _turns(self, ws, state):
        if not self.background_qwen or state != 'listen':
            return await super()._turns(ws, state)
        try:
            try:
                if ws.active is None:
                    await ws.acquire()
                instructions = self._dialog_instructions()
                if ws.instructions != instructions:
                    await ws.emit('session.update', session={'instructions': instructions})
                    ws.active[0].instructions = instructions
            except asyncio.TimeoutError:
                self.report('tour.qwen_connection_timeout', '问答连接尚未就绪，恢复讲解。')
                await self._play_retry_prompt()
                await self._finish_question()
                return 'wake'
            return await super()._turns(ws, state)
        finally:
            ws.release()

    def _ready_message(self):
        return 'Qwen导览已就绪；播放期间说“{}”或按Enter打断提问，回答后由本地恢复讲解。'.format(' / '.join(self.audio_options['wake_words']))
