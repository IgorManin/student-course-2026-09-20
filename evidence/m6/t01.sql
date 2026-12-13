-- Only the public educational fixture; never export checkpoints or arbitrary requests.
SELECT jsonb_pretty(jsonb_build_object(
 'request_id', e.request_id, 'event_id', e.id, 'run_id', e.run_id,
 'status', r.status, 'state_version', e.result->'state_schema_version',
 'route_decision', e.result->'route_decision', 'route_reason', e.result->'route_reason',
 'trace', e.result->'trace', 'tool_proposals', e.result->'tool_proposals',
 'llm_calls', (SELECT jsonb_agg(jsonb_build_object('call_id',id,'step',step,'model',model,'prompt_version',prompt_version,'error',error) ORDER BY created_at) FROM llm_calls WHERE run_id=e.run_id),
 'tool_selection_llm_calls', (SELECT count(*) FROM llm_calls WHERE run_id=e.run_id AND step='read_tools'),
 'executed_reads', (SELECT count(*) FROM jsonb_array_elements(e.result->'trace') x WHERE x ? 'observation'),
 'tickets', (SELECT jsonb_agg(jsonb_build_object('ticket_id',id,'fields',fields,'slot',slot,'status',status)) FROM tickets WHERE request_id=e.request_id),
 'outgoing', (SELECT jsonb_agg(jsonb_build_object('message_id',id,'kind',kind,'text',text,'idem_key',idem_key)) FROM messages WHERE request_id=e.request_id AND direction='out'),
 'actions', (SELECT jsonb_agg(jsonb_build_object('action_id',id,'kind',action_type,'status',status,'idem_key',idem_key,'result',result) ORDER BY action_type) FROM actions WHERE run_id=e.run_id)
)) FROM workflow_events e JOIN requests r ON r.id=e.request_id WHERE e.idem_key='form:mentor-t01-live';
