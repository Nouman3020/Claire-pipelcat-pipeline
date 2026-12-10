"""VERIFIED Pipecat 1.18 patterns for Claire. Reference only: not imported by the app.

Every import and constructor here was checked against the installed pipecat-ai 1.18.0 package.
Copy patterns from here; when you need anything else from Pipecat, verify it in
.venv/lib/python3.12/site-packages/pipecat/ before using it.
"""

import os

from fastapi import FastAPI, WebSocket
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.flows import FlowArgs, FlowManager, FlowsFunctionSchema, NodeConfig
from pipecat.flows.types import ContextStrategy, ContextStrategyConfig
from pipecat.frames.frames import EndFrame, STTUpdateSettingsFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.cartesia.tts import CartesiaTTSService
from pipecat.services.deepgram.flux.stt import DeepgramFluxSTTService
from pipecat.services.google.llm import GoogleLLMService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)
from pipecat.turns.user_mute import AlwaysUserMuteStrategy, FunctionCallUserMuteStrategy
from pipecat.workers.runner import WorkerRunner

app = FastAPI()


# ---------------------------------------------------------------- 1. Twilio media WebSocket
@app.websocket("/twilio/media")
async def twilio_media(websocket: WebSocket):
    await websocket.accept()
    # Reads Twilio's "connected" + "start" messages. call_data.call_id = CallSid,
    # call_data.stream_id = StreamSid, call_data.body = <Stream><Parameter> custom parameters.
    _transport_type, call_data = await parse_telephony_websocket(websocket)
    serializer = TwilioFrameSerializer(
        stream_sid=call_data.stream_id,
        call_sid=call_data.call_id,
        account_sid=os.environ["TWILIO_ACCOUNT_SID"],
        auth_token=os.environ["TWILIO_AUTH_TOKEN"],  # lets an EndFrame hang up the call
    )
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
        ),
    )
    await run_pipeline(transport, call_data.call_id)


# ---------------------------------------------------------------- 2. Pipeline per call
async def run_pipeline(transport: FastAPIWebsocketTransport, call_sid: str) -> None:
    stt = DeepgramFluxSTTService(
        api_key=os.environ["DEEPGRAM_API_KEY"],
        settings=DeepgramFluxSTTService.Settings(numerals=True, keyterm=["Claire"]),
    )
    llm = GoogleLLMService(
        api_key=os.environ["GOOGLE_API_KEY"],
        settings=GoogleLLMService.Settings(
            model=os.environ.get("GOOGLE_MODEL", "gemini-3.5-flash-lite"),
            # thinking: Pipecat sends the lowest thinking level Google documents for the model
        ),
    )
    tts = CartesiaTTSService(
        api_key=os.environ["CARTESIA_API_KEY"],
        settings=CartesiaTTSService.Settings(voice=os.environ["CARTESIA_VOICE_ID"]),
    )

    class ProtectedReads(AlwaysUserMuteStrategy):
        """Mute the caller only while the bot speaks AND protected is True."""

        def __init__(self):
            super().__init__()
            self.protected = False

        async def process_frame(self, frame) -> bool:
            return (await super().process_frame(frame)) and self.protected

    mute = ProtectedReads()
    aggregators = LLMContextAggregatorPair(
        LLMContext(),
        user_params=LLMUserAggregatorParams(
            vad_analyzer=SileroVADAnalyzer(),
            user_mute_strategies=[mute, FunctionCallUserMuteStrategy()],
            user_idle_timeout=8.0,
        ),
    )
    user_agg, assistant_agg = aggregators.user(), aggregators.assistant()

    pipeline = Pipeline(
        [transport.input(), stt, user_agg, llm, tts, transport.output(), assistant_agg]
    )
    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True, audio_in_sample_rate=8000, audio_out_sample_rate=8000
        ),
    )
    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)

    fm = FlowManager(worker=worker, llm=llm, context_aggregator=aggregators, transport=transport)
    fm.state.update(call_sid=call_sid, worker=worker, mute=mute)

    @transport.event_handler("on_client_connected")
    async def on_connected(transport, client):
        await fm.initialize(example_node())

    @transport.event_handler("on_client_disconnected")
    async def on_disconnected(transport, client):
        await runner.cancel()

    @user_agg.event_handler("on_user_turn_idle")
    async def on_idle(aggregator):
        await worker.queue_frames([TTSSpeakFrame("Are you still there?")])

    await runner.run()


# ---------------------------------------------------------------- 3. Flows node + function
async def submit_answer(args: FlowArgs, fm: FlowManager):
    # return (result_for_llm, next_node). next_node=None stays on the current node.
    return {"status": "ok"}, example_node()


def example_node() -> NodeConfig:
    return NodeConfig(
        name="example",
        role_message="You are Claire, a verification agent on a phone call. Be brief.",
        task_messages=[{"role": "developer", "content": "Classify the reply; call submit_answer."}],
        functions=[
            FlowsFunctionSchema(
                name="submit_answer",
                description="Record the caller's answer.",
                properties={"intent": {"type": "string", "enum": ["yes", "no", "unclear"]}},
                required=["intent"],
                handler=submit_answer,
            )
        ],
        pre_actions=[{"type": "tts_say", "text": "Do you agree to the terms?"}],  # code speaks
        respond_immediately=False,  # wait for the caller, do not let the LLM talk first
        context_strategy=ContextStrategyConfig(strategy=ContextStrategy.RESET),  # small context
    )


def end_node(text: str) -> NodeConfig:
    return NodeConfig(
        name="end",
        task_messages=[],
        functions=[],
        pre_actions=[{"type": "end_conversation", "text": text}],  # speaks, then EndFrame
        respond_immediately=False,
    )


# ---------------------------------------------------------------- 4. Mid-call STT tuning
async def tune_stt(fm: FlowManager, keyterms: list[str], patient: bool) -> None:
    frame = STTUpdateSettingsFrame(
        delta=DeepgramFluxSTTService.Settings(
            keyterm=keyterms, eot_threshold=0.85 if patient else 0.7
        )
    )
    await fm.state["worker"].queue_frame(frame)


async def hang_up(fm: FlowManager, goodbye: str) -> None:
    await fm.state["worker"].queue_frames([TTSSpeakFrame(goodbye), EndFrame()])
