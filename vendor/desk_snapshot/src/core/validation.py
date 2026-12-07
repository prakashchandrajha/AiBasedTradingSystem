from pydantic import BaseModel, Field, validator
from typing import Optional, List, Dict, Any

class BasePlayerSchema(BaseModel):
    symbol: str = Field(..., description='The instrument tradingsymbol (index option, future, or macro index)')
    timestamp: str = Field(..., description='Timestamp of the scraped data')

class ChartinkSchema(BasePlayerSchema):
    breakout_status: Optional[str] = Field(None, description='Breakout analysis status')
    volume_spurt: Optional[float] = Field(None, description='Volume spurt multiplier')

class InvestingSchema(BasePlayerSchema):
    macro_indicators: Optional[Dict[str, float]] = Field(default_factory=dict, description='Macro economic indicators')