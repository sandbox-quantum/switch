import { z } from 'zod';

/**
 * A card an agent attached to its message: the flat `{root, elements}` spec
 * Switch validated when it was posted and again when it was read
 * (`switch_core/ui_spec.py`), `root` naming the `Card`. The limits are the
 * server's to enforce; this only gives the shapes their types.
 */

const children = z.array(z.string());

const cardElement = z.object({
  type: z.literal('Card'),
  props: z.object({
    title: z.string().optional(),
    subtitle: z.string().optional(),
    imageUrl: z.string().optional(),
  }),
  children,
});

const sectionElement = z.object({ type: z.literal('Section'), props: z.object({}), children });

const textElement = z.object({
  type: z.literal('Text'),
  props: z.object({
    content: z.string(),
    style: z.enum(['plain', 'bold', 'muted']).optional(),
  }),
  children,
});

const fieldsElement = z.object({ type: z.literal('Fields'), props: z.object({}), children });

const fieldElement = z.object({
  type: z.literal('Field'),
  props: z.object({ label: z.string(), value: z.string() }),
  children,
});

const tableElement = z.object({
  type: z.literal('Table'),
  props: z.object({
    headers: z.array(z.string()),
    rows: z.array(z.array(z.string())),
    align: z.array(z.enum(['left', 'center', 'right'])).optional(),
    caption: z.string().optional(),
  }),
  children,
});

export const pieChartSchema = z.object({
  type: z.literal('pie'),
  segments: z.array(z.object({ label: z.string(), value: z.number() })),
});
export type PieChart = z.infer<typeof pieChartSchema>;

export const seriesChartSchema = z.object({
  type: z.enum(['bar', 'line', 'area']),
  categories: z.array(z.string()),
  series: z.array(z.object({ name: z.string(), values: z.array(z.number()) })),
  xLabel: z.string().optional(),
  yLabel: z.string().optional(),
});
export type SeriesChart = z.infer<typeof seriesChartSchema>;

const chartElement = z.object({
  type: z.literal('Chart'),
  props: z.object({
    title: z.string(),
    chart: z.union([pieChartSchema, seriesChartSchema]),
  }),
  children,
});

const dividerElement = z.object({ type: z.literal('Divider'), props: z.object({}), children });

const imageElement = z.object({
  type: z.literal('Image'),
  props: z.object({ url: z.string(), alt: z.string() }),
  children,
});

/**
 * The room members who may press an Actions' Buttons, or one Button, by name;
 * a Button's own list replaces its Actions'. Switch checks every press against
 * them, so a client has nothing to enforce.
 */
const pressers = z.array(z.string()).optional();

const actionsElement = z.object({
  type: z.literal('Actions'),
  props: z.object({ pressers }),
  children,
});

export const uiButtonSchema = z.object({
  id: z.string(),
  label: z.string(),
  style: z.enum(['primary', 'danger', 'default']).optional(),
  value: z.string().optional(),
  pressers,
});
export type UIButton = z.infer<typeof uiButtonSchema>;

const buttonElement = z.object({ type: z.literal('Button'), props: uiButtonSchema, children });

const linkButtonElement = z.object({
  type: z.literal('LinkButton'),
  props: z.object({ label: z.string(), url: z.string() }),
  children,
});

export const uiElementSchema = z.discriminatedUnion('type', [
  cardElement,
  sectionElement,
  textElement,
  fieldsElement,
  fieldElement,
  tableElement,
  chartElement,
  dividerElement,
  imageElement,
  actionsElement,
  buttonElement,
  linkButtonElement,
]);
export type UIElement = z.infer<typeof uiElementSchema>;

export const uiSpecSchema = z.object({
  root: z.string(),
  elements: z.record(z.string(), uiElementSchema),
});
export type UISpec = z.infer<typeof uiSpecSchema>;

/** Who answered a card, and the label of the button they pressed. */
export const chatCardAnswerSchema = z.object({ by: z.string(), label: z.string() });
export type ChatCardAnswer = z.infer<typeof chatCardAnswerSchema>;

/** On the message a press became: the card's message id, and the button's id and label. */
export const chatCardPressSchema = z.object({
  cardId: z.string(),
  action: z.string(),
  label: z.string(),
});
export type ChatCardPress = z.infer<typeof chatCardPressSchema>;
